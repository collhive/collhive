/**
 * Sociable tests for the AutomationsScreen, AutomationRow, and
 * AutomationNamePrompt components. `NewAutomationForm` was retired —
 * "+ New" now opens AutomationNamePrompt, which
 * creates a starter automation and opens it in the composer.
 *
 * External seam mocked: the CollHiveClient (api-client calls — outbound HTTP).
 * Everything else is real: real React components, real state transitions,
 * real rendering through @testing-library.
 */
import { ApiError, AutomationGraphValidationError } from "@collhive/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { describe, expect, it, vi } from "vitest";
import AutomationsScreen from "./AutomationsScreen";

// Long end-to-end UI walks: they take 3-5 s on an idle box and must not fail on a slow CI box.
const LONG_UI_WALK_TIMEOUT_MS = 30_000;
const stubBlock = {
  id: "block-1",
  kind: "action",
  subtype: "ai_step",
  display_name: "Daily Digest",
  description: "Sends a daily AI digest",
  parameter_schema: {
    type: "object",
    properties: {
      focus: {
        type: "string",
        title: "Focus",
        description: "What to focus on",
      },
    },
    required: ["focus"],
  },
  max_autonomy: null,
};

const stubWebhookBlock = {
  id: "trigger-webhook-1",
  kind: "trigger",
  subtype: "webhook",
  display_name: "Webhook",
  description: "Fire this automation via an inbound HTTP call.",
  parameter_schema: {},
  max_autonomy: null,
};

const stubScheduledBlock = {
  id: "trigger-scheduled-1",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  description: "Run this automation on a schedule.",
  parameter_schema: {},
  max_autonomy: null,
};

const stubDeliveryBlock = {
  id: "delivery-chat-1",
  kind: "delivery",
  subtype: "chat",
  display_name: "Chat Delivery",
  description: "Deliver the result as a chat message.",
  parameter_schema: {},
  max_autonomy: null,
};

/**
 * A 'kind=delivery subtype=webhook' block — selecting it
 * is what turns on the Delivery target URL input in NewAutomationForm.
 */
const stubDeliveryWebhookBlock = {
  id: "delivery-webhook-1",
  kind: "delivery",
  subtype: "webhook",
  display_name: "Webhook Delivery",
  description: "Deliver the result to an outbound webhook.",
  parameter_schema: {},
  max_autonomy: null,
};

const stubAutomation = {
  id: "auto-1",
  display_name: "My Digest",
  enabled: true,
  status: "active",
  last_run_at: null,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-01T00:00:00Z",
  steps: [
    {
      id: "step-trigger",
      block_id: "block-1",
      role: "trigger",
      position: 0,
      params: { cron: "0 8 * * *" },
      next_run_at: null,
    },
    {
      id: "step-action",
      block_id: "block-1",
      role: "action",
      position: 1,
      params: { focus: "sales" },
      next_run_at: null,
    },
  ],
};

const stubAutomationPausedReconsent = {
  ...stubAutomation,
  id: "auto-2",
  display_name: "Paused Digest",
  enabled: false,
  status: "paused_reconsent",
};

const stubAutomationError = {
  ...stubAutomation,
  id: "auto-3",
  display_name: "Broken Digest",
  status: "error",
  last_error:
    '⚠️ Automation "Broken Digest" could not complete because it needed clarification: ' +
    '"which email account?". Unattended automations can\'t answer follow-up questions...',
};

/**
 * A webhook-triggered automation (rotation slice) — the read-side
 * signal for "this automation has a Rotate secret action" is a non-empty
 * `webhooks[]`; `webhooks[].secret` stays null on list/get (only
 * create/rotate responses ever carry it — see backend/schemas/automations.py).
 */
const stubWebhookAutomation = {
  ...stubAutomation,
  id: "auto-webhook",
  display_name: "Webhook Digest",
  webhooks: [
    {
      step_id: "step-trigger-wh",
      rotate_token: "step-trigger-wh",
      step_name: "Webhook Trigger",
      url: "https://collhive.example/api/automations/webhooks/abc123",
      auth_mode: "token",
      signature_header: null,
      secret: null,
    },
  ],
  steps: [
    {
      id: "step-trigger-wh",
      block_id: "trigger-webhook-1",
      role: "trigger",
      position: 0,
      params: {},
    },
    {
      id: "step-action-wh",
      block_id: "block-1",
      role: "action",
      position: 1,
      params: { focus: "sales" },
    },
  ],
};

/**
 * Routes on the `kind` argument like the real endpoint does (action default,
 * trigger/delivery on request) rather than a fragile mockResolvedValueOnce
 * chain — AutomationsScreen calls listAutomationBlocks(),
 * listAutomationBlocks("trigger"), and listAutomationBlocks("delivery") in
 * the same loadData(), and their relative ordering/timing isn't a contract
 * worth pinning a test to. `triggerBlocks`/`deliveryBlocks` default to a
 * seeded-looking scheduled-trigger/chat-delivery pair
 * (`AutomationCreate.trigger_block_id`/`delivery_block_id` are now REQUIRED,
 * so the starter-creation flow needs both to be present by default the way
 * a real seeded deployment always has them); pass `[]` explicitly for a
 * test that means to exercise the "none available" defensive path.
 */
function makeListAutomationBlocks(
  actionBlocks: unknown[],
  triggerBlocks: unknown[] = [stubScheduledBlock],
  deliveryBlocks: unknown[] = [stubDeliveryBlock]
) {
  return vi.fn((kind?: string) =>
    Promise.resolve(
      kind === "trigger" ? triggerBlocks : kind === "delivery" ? deliveryBlocks : actionBlocks
    )
  );
}

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    listAutomations: vi.fn().mockResolvedValue([stubAutomation]),
    // The Board's real data source (fidelity fix) — the
    // list endpoint is deliberately lean (no edges/paths/blocked_write_tools
    // on real data), so `listAutomations` fixtures in this file stay lean
    // too, and every graph-bearing test overrides THIS mock instead. The
    // default here mirrors `stubAutomation` (also lean — no edges/paths
    // fields at all), matching what a real lean automation with no branches
    // looks like on the detail endpoint too.
    getAutomation: vi.fn().mockResolvedValue(stubAutomation),
    listAutomationBlocks: makeListAutomationBlocks([stubBlock]),
    // The connected, usable personas — the create flow's picker
    // and the list's heading order.
    listPersonas: vi.fn().mockResolvedValue([{ id: "persona-1", name: "Persona One" }]),
    // The composer's "Your skills" group.
    listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
    createAutomation: vi.fn().mockResolvedValue({
      ...stubAutomation,
      id: "auto-new",
      display_name: "New Automation",
    }),
    updateAutomation: vi
      .fn()
      .mockResolvedValue({ ...stubAutomation, enabled: false, status: "disabled" }),
    deleteAutomation: vi.fn().mockResolvedValue(undefined),
    runAutomation: vi.fn().mockResolvedValue({ automation_id: "auto-1", status: "started" }),
    resumeAutomation: vi
      .fn()
      .mockResolvedValue({ ...stubAutomation, status: "active", last_error: null }),
    rotateWebhookSecret: vi.fn().mockResolvedValue({
      ...stubWebhookAutomation,
      webhooks: [{ ...stubWebhookAutomation.webhooks[0], secret: "rotated-secret-value" }],
    }),
    ...overrides,
  } as unknown as Parameters<typeof AutomationsScreen>[0]["client"];
}

describe("AutomationsScreen — list view", () => {
  it("shows loading state initially then renders automations", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);

    expect(screen.getByText("Loading…")).toBeTruthy();
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
  });

  it("renders the status badge for an active automation", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    expect(screen.getByText("ACTIVE")).toBeTruthy();
  });

  it("renders schedule summary from trigger step params", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Cron 0 8 * * * · UTC")).toBeTruthy());
  });

  it("shows empty state when no automations", async () => {
    const client = makeClient({ listAutomations: vi.fn().mockResolvedValue([]) });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());
  });

  it("shows paused_reconsent hint for that status", async () => {
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomationPausedReconsent]),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/Reconnect your integration/)).toBeTruthy());
  });
});

describe("AutomationsScreen — next-run line (Part A)", () => {
  it("shows 'Not scheduled' when next_run_at is null", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    expect(screen.getByText("Not scheduled")).toBeTruthy();
  });

  it("shows a friendly next-run date/time when next_run_at is set", async () => {
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([
        {
          ...stubAutomation,
          steps: stubAutomation.steps.map((s) =>
            s.role === "trigger" ? { ...s, next_run_at: "2026-07-14T08:00:00Z" } : s
          ),
        },
      ]),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    expect(screen.getByText(/^Next run: 14 Jul \d{2}:\d{2}$/)).toBeTruthy();
  });
});

describe("AutomationsScreen — error detail (Part B)", () => {
  it("shows the last_error detail line when status=error", async () => {
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomationError]),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Broken Digest")).toBeTruthy());
    expect(screen.getByText(/needed clarification/)).toBeTruthy();
  });

  it("does not show a last_error detail line for a healthy active automation", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    expect(screen.queryByText(/needed clarification/)).toBeNull();
  });
});

describe("AutomationsScreen — resume (Part C)", () => {
  it("shows a Resume button only for status=error", async () => {
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomation, stubAutomationError]),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Broken Digest")).toBeTruthy());

    // Exactly one Resume button — for the errored automation only.
    expect(screen.getAllByRole("button", { name: /resume automation/i })).toHaveLength(1);
  });

  it("does not show a Resume button for a healthy active automation", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    expect(screen.queryByRole("button", { name: /resume automation/i })).toBeNull();
  });

  it("calls resumeAutomation and updates the row with the resumed state", async () => {
    const user = userEvent.setup();
    const resumeFn = vi.fn().mockResolvedValue({
      ...stubAutomationError,
      status: "active",
      last_error: null,
      steps: stubAutomationError.steps.map((s) =>
        s.role === "trigger" ? { ...s, next_run_at: "2026-07-14T08:00:00Z" } : s
      ),
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomationError]),
      resumeAutomation: resumeFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Broken Digest")).toBeTruthy());

    const resumeButton = screen.getByRole("button", { name: /resume automation/i });
    await user.click(resumeButton);

    expect(resumeFn).toHaveBeenCalledWith("auto-3");
    await waitFor(() => expect(screen.getByText("ACTIVE")).toBeTruthy());
    expect(screen.queryByText(/needed clarification/)).toBeNull();
    expect(screen.queryByRole("button", { name: /resume automation/i })).toBeNull();
  });

  it("shows 'Resuming…' while the resume request is in flight", async () => {
    const user = userEvent.setup();
    let resolveResume: (value: unknown) => void = () => {};
    const resumeFn = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveResume = resolve;
        })
    );
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomationError]),
      resumeAutomation: resumeFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Broken Digest")).toBeTruthy());

    const resumeButton = screen.getByRole("button", { name: /resume automation/i });
    await user.click(resumeButton);

    expect(screen.getByText("Resuming…")).toBeTruthy();
    resolveResume({ ...stubAutomationError, status: "active", last_error: null });
    await waitFor(() => expect(screen.queryByText("Resuming…")).toBeNull());
  });
});

describe("AutomationsScreen — enable/disable toggle", () => {
  it("calls updateAutomation with enabled=false when toggling off", async () => {
    const user = userEvent.setup();
    const updateFn = vi.fn().mockResolvedValue({ ...stubAutomation, enabled: false });
    const client = makeClient({ updateAutomation: updateFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    const toggle = screen.getByRole("switch", { name: /disable automation/i });
    await user.click(toggle);
    expect(updateFn).toHaveBeenCalledWith("auto-1", { enabled: false });
  });
});

describe("AutomationsScreen — delete flow", () => {
  it("shows confirm prompt on Delete click and calls deleteAutomation on confirm", async () => {
    const user = userEvent.setup();
    const deleteFn = vi.fn().mockResolvedValue(undefined);
    const client = makeClient({ deleteAutomation: deleteFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    // Click Delete to enter confirm mode
    await user.click(screen.getByRole("button", { name: /delete automation/i }));
    expect(screen.getByText("Delete this automation?")).toBeTruthy();

    // Click the confirm Delete button
    const confirmBtn = screen.getByRole("button", { name: "Delete" });
    await user.click(confirmBtn);
    expect(deleteFn).toHaveBeenCalledWith("auto-1");

    // Row should be removed
    await waitFor(() => expect(screen.queryByText("My Digest")).toBeNull());
  });

  it("cancels delete on Cancel click", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /delete automation/i }));
    expect(screen.getByText("Delete this automation?")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("Delete this automation?")).toBeNull();
    expect(screen.getByText("My Digest")).toBeTruthy();
  });
});

describe("AutomationsScreen — run now", () => {
  it("calls runAutomation and shows a Running… state while in flight", async () => {
    const user = userEvent.setup();
    let resolveRun: (value: { automation_id: string; status: string }) => void = () => {};
    const runFn = vi.fn(
      () =>
        new Promise<{ automation_id: string; status: string }>((resolve) => {
          resolveRun = resolve;
        })
    );
    const client = makeClient({ runAutomation: runFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    const runButton = screen.getByRole("button", { name: /run automation now/i });
    expect(runButton.textContent).toBe("Run now");

    await user.click(runButton);

    expect(runFn).toHaveBeenCalledWith("auto-1");
    expect(screen.getByText("Running…")).toBeTruthy();

    resolveRun({ automation_id: "auto-1", status: "started" });
    await waitFor(() => expect(screen.getByText("Run now")).toBeTruthy());
  });

  it("calls onRunSettled after the run request resolves, to refresh the conversation list", async () => {
    const user = userEvent.setup();
    const onRunSettled = vi.fn();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} onRunSettled={onRunSettled} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /run automation now/i }));

    await waitFor(() => expect(onRunSettled).toHaveBeenCalledTimes(1));
  });

  it("calls onRunSettled and recovers even when the request fails (e.g. 409 already running)", async () => {
    const user = userEvent.setup();
    const onRunSettled = vi.fn();
    const runFn = vi.fn().mockRejectedValue(new Error("409: already running"));
    const client = makeClient({ runAutomation: runFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} onRunSettled={onRunSettled} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /run automation now/i }));

    await waitFor(() => expect(onRunSettled).toHaveBeenCalledTimes(1));
    expect(screen.getByText("Run now")).toBeTruthy();
  });
});

describe("AutomationsScreen — '+ New' starter creation", () => {
  it("opens a bare name prompt, not the old wizard", async () => {
    const user = userEvent.setup();
    const client = makeClient({ listAutomations: vi.fn().mockResolvedValue([]) });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));

    expect(screen.getByLabelText("Name")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Create" })).toBeTruthy();
    // None of the old wizard's fields exist any more.
    expect(document.getElementById("param-focus")).toBeNull();
    expect(screen.queryByLabelText("Delivery")).toBeNull();
    expect(screen.queryByRole("radiogroup", { name: /trigger type/i })).toBeNull();
    expect(screen.queryByLabelText(/Schedule/)).toBeNull();
  });

  it("creates the starter shape (seeded scheduled trigger daily 09:00, seeded ai_step, empty params) and opens the composer on the new automation", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn().mockResolvedValue({
      ...stubAutomation,
      id: "auto-starter",
      display_name: "My New Automation",
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      createAutomation: createFn,
      getAutomation: vi.fn().mockResolvedValue({
        ...stubAutomation,
        id: "auto-starter",
        display_name: "My New Automation",
      }),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "My New Automation");
    await user.click(screen.getByRole("button", { name: "Create" }));

    // trigger_block_id/delivery_block_id are REQUIRED (no
    // backend seeded-default fallback any more) — the default fixture's
    // scheduled-trigger/chat-delivery blocks (see makeListAutomationBlocks)
    // are what the starter flow sends.
    expect(createFn).toHaveBeenCalledWith({
      display_name: "My New Automation",
      persona_id: "persona-1",
      action_block_id: stubBlock.id,
      action_params: {},
      schedule: { cron: "0 9 * * *" },
      trigger_block_id: stubScheduledBlock.id,
      delivery_block_id: stubDeliveryBlock.id,
    });

    // The composer opens immediately on the new automation — no intermediate
    // "back to the list" step. The Board itself only renders once the
    // `getAutomation` detail fetch lands (a separate microtask from the
    // shell chrome, which can render off the lean row alone) — waitFor
    // both independently rather than assuming they land in the same tick.
    await waitFor(() => expect(screen.getByText("My New Automation")).toBeTruthy());
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
  });

  it("picks the scheduled-subtype trigger block even when a webhook trigger block is also in the catalogue", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn().mockResolvedValue({
      ...stubAutomation,
      id: "auto-starter-2",
      display_name: "With Blocks",
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      listAutomationBlocks: makeListAutomationBlocks(
        [stubBlock],
        [stubWebhookBlock, stubScheduledBlock],
        [stubDeliveryBlock]
      ),
      createAutomation: createFn,
      getAutomation: vi.fn().mockResolvedValue({
        ...stubAutomation,
        id: "auto-starter-2",
        display_name: "With Blocks",
      }),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "With Blocks");
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(createFn).toHaveBeenCalledWith({
      display_name: "With Blocks",
      persona_id: "persona-1",
      action_block_id: stubBlock.id,
      action_params: {},
      schedule: { cron: "0 9 * * *" },
      trigger_block_id: stubScheduledBlock.id,
      delivery_block_id: stubDeliveryBlock.id,
    });
  });

  it("selects the chat-subtype delivery block regardless of catalogue ordering, never a webhook delivery block", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn().mockResolvedValue({
      ...stubAutomation,
      id: "auto-starter-3",
      display_name: "Webhook First",
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      // The backend's blocks-list endpoint has no ORDER BY — a
      // deployment where an admin authored an outbound delivery/webhook
      // block can return it as deliveryBlocks[0]. Reproduces exactly that
      // arbitrary ordering: the webhook block sorts before the chat block.
      listAutomationBlocks: makeListAutomationBlocks(
        [stubBlock],
        [stubScheduledBlock],
        [stubDeliveryWebhookBlock, stubDeliveryBlock]
      ),
      createAutomation: createFn,
      getAutomation: vi.fn().mockResolvedValue({
        ...stubAutomation,
        id: "auto-starter-3",
        display_name: "Webhook First",
      }),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "Webhook First");
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(createFn.mock.calls[0][0]).toMatchObject({
      delivery_block_id: stubDeliveryBlock.id,
    });
    // The composer opens on the new automation — "+ New" is not a dead end.
    await waitFor(() => expect(screen.getByText("Webhook First")).toBeTruthy());
  });

  it("shows an error and never calls createAutomation when no scheduled trigger / chat delivery block is available", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      listAutomationBlocks: makeListAutomationBlocks([stubBlock], [], []),
      createAutomation: createFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "No blocks");
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(createFn).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.getByText(/No scheduled trigger \/ chat delivery block is available/)
      ).toBeTruthy()
    );
  });

  it("shows a distinct 'couldn't load the catalogue' error (not the 'no block available' copy) when the trigger/delivery fetch failed, and never calls createAutomation", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn();
    // Both the mount-time fetch AND the in-click retry fail — deterministic
    // proof this is the FAILED-FETCH copy/path, distinct from the
    // succeeded-but-empty case covered by the test above.
    const listAutomationBlocks = vi.fn((kind?: string) => {
      if (kind === "trigger" || kind === "delivery") {
        return Promise.reject(new Error("network down"));
      }
      return Promise.resolve([stubBlock]);
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      listAutomationBlocks,
      createAutomation: createFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "Catalogue down");
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(createFn).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByText(/Couldn't load the automation catalogue/)).toBeTruthy()
    );
    // Never the OTHER copy — the two cases must read as genuinely distinct.
    expect(
      screen.queryByText(/No scheduled trigger \/ chat delivery block is available/)
    ).toBeNull();
  });

  it("retries the catalogue fetch inline and creates successfully once the retry succeeds", async () => {
    const user = userEvent.setup();
    const created = { ...stubAutomation, id: "auto-retry", display_name: "Retried" };
    const createFn = vi.fn().mockResolvedValue(created);
    let triggerCalls = 0;
    let deliveryCalls = 0;
    // Fails exactly once for each kind (the mount-time fetch) — the SAME
    // click's inline retry (handleCreateStarter's own re-fetch) is the
    // second call, which succeeds.
    const listAutomationBlocks = vi.fn((kind?: string) => {
      if (kind === "trigger") {
        triggerCalls += 1;
        return triggerCalls === 1
          ? Promise.reject(new Error("network down"))
          : Promise.resolve([stubScheduledBlock]);
      }
      if (kind === "delivery") {
        deliveryCalls += 1;
        return deliveryCalls === 1
          ? Promise.reject(new Error("network down"))
          : Promise.resolve([stubDeliveryBlock]);
      }
      return Promise.resolve([stubBlock]);
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      listAutomationBlocks,
      createAutomation: createFn,
      getAutomation: vi.fn().mockResolvedValue(created),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "Retried");
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(createFn).toHaveBeenCalledWith({
        display_name: "Retried",
        persona_id: "persona-1",
        action_block_id: stubBlock.id,
        action_params: {},
        schedule: { cron: "0 9 * * *" },
        trigger_block_id: stubScheduledBlock.id,
        delivery_block_id: stubDeliveryBlock.id,
      })
    );
    // The composer opens on the new automation — the retry didn't dead-end.
    await waitFor(() => expect(screen.getByText("Retried")).toBeTruthy());
  });

  it("a blank (or whitespace-only) name falls back to 'Untitled automation'", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn().mockResolvedValue({
      ...stubAutomation,
      id: "auto-untitled",
      display_name: "Untitled automation",
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      createAutomation: createFn,
      getAutomation: vi.fn().mockResolvedValue({
        ...stubAutomation,
        id: "auto-untitled",
        display_name: "Untitled automation",
      }),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "   ");
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(createFn).toHaveBeenCalledWith(
      expect.objectContaining({ display_name: "Untitled automation" })
    );
  });

  it("Cancel returns to the list without creating anything", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      createAutomation: createFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.getByText(/No automations yet/)).toBeTruthy();
    expect(createFn).not.toHaveBeenCalled();
  });

  it("shows an error and stays on the prompt when the create call fails", async () => {
    const user = userEvent.setup();
    const createFn = vi.fn().mockRejectedValue(new Error("network down"));
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      createAutomation: createFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /New/ }));
    // The Automations screen asks for the persona first.
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "Will Fail");
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(screen.getByText("network down")).toBeTruthy());
    // Still on the prompt — never silently dropped back to the list.
    expect(screen.getByLabelText("Name")).toBeTruthy();
  });
});

describe("AutomationsScreen — Escape to close", () => {
  it("calls onClose when Escape is pressed", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={onClose} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalled();
  });
});

// The Escape handler used to nest
// a side effect (`onClose()`) inside a `setState` updater, which React
// double-invokes under <StrictMode> (the Next.js App Router dev default).
// A single Escape press must back out exactly ONE level, never two, no
// matter how many times React re-invokes the (now pure) updater/effect.
describe("AutomationsScreen — Escape under StrictMode (regression)", () => {
  it("one Escape from an OPEN automation with nothing selected backs out only — never also calls onClose", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient();
    render(
      <StrictMode>
        <AutomationsScreen client={client} onClose={onClose} />
      </StrictMode>
    );
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

    await user.keyboard("{Escape}");

    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByText("Back to chat")).toBeTruthy();
  });

  it("one Escape from the list view calls onClose exactly once, not twice", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient();
    render(
      <StrictMode>
        <AutomationsScreen client={client} onClose={onClose} />
      </StrictMode>
    );
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.keyboard("{Escape}");

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("a selected Board card, then Escape, deselects only — the automation stays open, onClose is not called", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient();
    render(
      <StrictMode>
        <AutomationsScreen client={client} onClose={onClose} />
      </StrictMode>
    );
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
    // stubAutomation's trigger AND action steps share the same block_id, so
    // both cards render the same title ("Daily Digest") — either works for
    // this selection test; take the first.
    const card = screen
      .getAllByText("Daily Digest")[0]
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(card);
    expect(card.style.border).toContain("1.5px");

    await user.keyboard("{Escape}");

    expect(card.style.border).not.toContain("1.5px");
    expect(screen.getByRole("button", { name: "Board" })).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("AutomationsScreen — rotate webhook secret (rotation slice)", () => {
  it("shows Rotate secret only for a webhook automation, not a scheduled one", async () => {
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomation, stubWebhookAutomation]),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Webhook Digest")).toBeTruthy());

    // Exactly one trigger button — for the webhook automation only.
    expect(screen.getAllByRole("button", { name: /rotate webhook secret/i })).toHaveLength(1);
  });

  it("shows no Rotate action for a scheduled-only list", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    expect(screen.queryByRole("button", { name: /rotate webhook secret/i })).toBeNull();
  });

  it("shows a confirm step before rotating; Cancel backs out without calling the client", async () => {
    const user = userEvent.setup();
    const rotateFn = vi.fn();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubWebhookAutomation]),
      rotateWebhookSecret: rotateFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Webhook Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /rotate webhook secret/i }));
    expect(screen.getByText(/stops working immediately/i)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText(/stops working immediately/i)).toBeNull();
    expect(rotateFn).not.toHaveBeenCalled();
  });

  it("confirming calls rotateWebhookSecret and pops the reveal with the returned new secret", async () => {
    const user = userEvent.setup();
    const rotateFn = vi.fn().mockResolvedValue({
      ...stubWebhookAutomation,
      webhooks: [{ ...stubWebhookAutomation.webhooks[0], secret: "brand-new-secret-value" }],
    });
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubWebhookAutomation]),
      rotateWebhookSecret: rotateFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Webhook Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /rotate webhook secret/i }));
    await user.click(screen.getByRole("button", { name: "Rotate secret" }));

    expect(rotateFn).toHaveBeenCalledWith("auto-webhook");

    // The reveal panel shows the new secret — driven by the SAME
    // WebhookSecretReveal/revealedWebhook path the create flow uses.
    await waitFor(() => expect(screen.getByText("brand-new-secret-value")).toBeTruthy());
    expect(screen.getByText(stubWebhookAutomation.webhooks[0].url)).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toMatch(/shown only once/i);

    // "Done" returns to the list; the row is still shown as a webhook automation.
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText("brand-new-secret-value")).toBeNull();
    expect(screen.getByText("Webhook Digest")).toBeTruthy();
  });

  it("shows 'Rotating…' while the rotate request is in flight", async () => {
    const user = userEvent.setup();
    let resolveRotate: (value: unknown) => void = () => {};
    const rotateFn = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveRotate = resolve;
        })
    );
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubWebhookAutomation]),
      rotateWebhookSecret: rotateFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Webhook Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: /rotate webhook secret/i }));
    await user.click(screen.getByRole("button", { name: "Rotate secret" }));

    expect(screen.getByText("Rotating…")).toBeTruthy();
    resolveRotate({
      ...stubWebhookAutomation,
      webhooks: [{ ...stubWebhookAutomation.webhooks[0], secret: "s" }],
    });
    await waitFor(() => expect(screen.queryByText("Rotating…")).toBeNull());
  });
});

describe("AutomationsScreen — nav destination in the main panel", () => {
  it("renders an index/list header with a back-to-chat control and no composer shell chrome", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    expect(screen.getByText("Automations")).toBeTruthy();
    expect(screen.getByText("Back to chat")).toBeTruthy();
    // The single-automation shell's toolbar (Board/Canvas/Validate/Save)
    // must NOT be present in the index view.
    expect(screen.queryByRole("button", { name: "Board" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("calls onClose when 'Back to chat' is clicked from the index view", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={onClose} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByText("Back to chat"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("opens the composer shell for one automation on 'Open', showing its name/status and an inert toolbar", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    expect(client.getAutomation).toHaveBeenCalledWith("auto-1");

    // Toolbar shows the opened automation's name + ACTIVE (enabled + status=active).
    expect(screen.getByRole("button", { name: "Board" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    // "ACTIVE" appears once — only the toolbar's status pill; the real Board
    // has no second AutomationRow/status badge embedded.
    expect(screen.getAllByText("ACTIVE")).toHaveLength(1);
    // The real graph-backed Board renders once the FETCHED detail arrives
    // (fidelity fix) — not a placeholder, and not the
    // lean list row.
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
    expect(screen.getByText("CHECK")).toBeTruthy();
    expect(screen.getByText("DO")).toBeTruthy();
    expect(screen.getByText("SEND")).toBeTruthy();
    // stubAutomation has no condition step — the sparse-state hint shows.
    expect(screen.getByText("This automation has no branches yet.")).toBeTruthy();
    // Run now/Delete/enable-toggle are no longer part of the opened view —
    // the Board carries no such controls; they stay
    // on the index/list row.
    expect(screen.queryByRole("button", { name: /run automation now/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /delete automation/i })).toBeNull();
    // The index view's own header/list is gone while a single automation is open.
    expect(screen.queryByText("Back to chat")).toBeNull();
  });

  it("shows EDITING for a disabled automation opened in the shell", async () => {
    const user = userEvent.setup();
    const disabled = { ...stubAutomation, enabled: false };
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([disabled]),
      getAutomation: vi.fn().mockResolvedValue(disabled),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    // Shown immediately from the lean list row (title/status/enabled are
    // identical on list vs detail — see AutomationsScreen.tsx), and stays
    // EDITING once the (matching) fetched detail arrives too.
    expect(screen.getByText("EDITING")).toBeTruthy();
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
    expect(screen.getByText("EDITING")).toBeTruthy();
  });

  it("goes back to the index/list view via the shell's back affordance", async () => {
    const user = userEvent.setup();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    expect(screen.getByRole("button", { name: "Board" })).toBeTruthy();
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

    await user.click(screen.getByText("Automations"));
    expect(screen.getByText("Back to chat")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Board" })).toBeNull();
  });

  it("toggling enabled from the index list still works normally, and is reflected if the automation is later opened", async () => {
    // Toggle/Run/Delete moved off the opened Board view (it
    // carries none of these; they now live only on the
    // index/list row, see the "opens the composer shell..." test above).
    // This covers the still-real path: toggle from the list, then open.
    const user = userEvent.setup();
    const disabled = { ...stubAutomation, enabled: false, status: "disabled" };
    const updateFn = vi.fn().mockResolvedValue(disabled);
    // getAutomation mirrors the now-toggled server state — a real re-fetch
    // after the toggle would return exactly this.
    const client = makeClient({
      updateAutomation: updateFn,
      getAutomation: vi.fn().mockResolvedValue(disabled),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("switch", { name: /disable automation/i }));
    expect(updateFn).toHaveBeenCalledWith("auto-1", { enabled: false });
    await waitFor(() => expect(screen.getByText("DISABLED")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    expect(screen.getByText("EDITING")).toBeTruthy();
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
    expect(screen.getByText("EDITING")).toBeTruthy();
  });

  it("Escape backs out of an opened automation first, then out to chat on a second press", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={onClose} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    expect(screen.getByRole("button", { name: "Board" })).toBeTruthy();
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

    await user.keyboard("{Escape}");
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByText("Back to chat")).toBeTruthy();

    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("AutomationsScreen — graph-backed Board wiring", () => {
  // The LEAN list row — no `edges`/`paths` at all, matching what the real
  // list endpoint actually returns (fidelity fix). This is
  // the ONLY shape `listAutomations` fixtures in this describe block ever
  // use — a test that could pass with graph data sitting on the list mock
  // would be exactly the masked-fixture bug.
  const conditionAutomationRow = {
    ...stubAutomation,
    id: "auto-branch",
    display_name: "Invoice watch",
    steps: [
      { id: "step-trigger", block_id: "block-1", role: "trigger", position: 0, params: {} },
      {
        id: "step-condition",
        block_id: "block-1",
        role: "condition",
        position: 0,
        params: { left_ref: "{overdue}", operator: "gt", right: "0" },
      },
      { id: "step-action", block_id: "block-1", role: "action", position: 0, params: {} },
    ],
  };

  // The graph-bearing DETAIL — same automation, but as `GET
  // /api/automations/{id}` (`include_graph=True`) actually returns it. Only
  // ever wired onto a `getAutomation` mock, never onto `listAutomations`.
  const conditionAutomationDetail = {
    ...conditionAutomationRow,
    edges: [
      { id: "e0", from_step_id: "step-trigger", to_step_id: "step-condition", outcome_key: null },
      { id: "e1", from_step_id: "step-condition", to_step_id: "step-action", outcome_key: "yes" },
    ],
    paths: [
      {
        id: "path-yes",
        condition_step_id: "step-condition",
        outcome_key: "yes",
        name: "Overdue",
        color: "#d9b878",
        when: "true",
      },
    ],
  };

  it("wires the real paths bar from the FETCHED detail's paths (pill + name), never from the lean list row", async () => {
    const user = userEvent.setup();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([conditionAutomationRow]),
      getAutomation: vi.fn().mockResolvedValue(conditionAutomationDetail),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    expect(client.getAutomation).toHaveBeenCalledWith("auto-branch");

    await waitFor(() => expect(screen.getByText("Overdue")).toBeTruthy());
    expect(screen.getByText("PATHS")).toBeTruthy();
    // Real count label, derived from the automation's actual steps.
    expect(screen.getByText(/3 steps · 1 trigger · 0 deliveries/)).toBeTruthy();
  });

  // master rendered the
  // paths-bar count label off the lean list row's OWN `steps` (real, not
  // guessed — `list_automations` calls `load_steps` for every row) while
  // the graph-bearing `getAutomation` detail fetch was still in flight, so
  // "0 steps · 0 triggers · 0 deliveries" never flashed. The composer
  // extraction regressed this; the `initialSteps` seam is wired
  // into the ADMIN host too — this pins it on THIS (employee) composer,
  // which is where the regression was actually reported.
  it("shows the lean list row's real counts while the detail fetch is still in flight, not a flash of zeroes", async () => {
    const user = userEvent.setup();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomation]),
      // Never resolves within this test — the count label must be correct
      // from the very first render, before any fetch settles.
      getAutomation: vi.fn(() => new Promise<never>(() => {})),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));

    // stubAutomation has a trigger + an action step, no delivery.
    expect(screen.getByText("2 steps · 1 trigger · 0 deliveries")).toBeTruthy();
  });

  it("selecting a Board card applies the selection ring; Escape deselects it before backing out of the automation", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([conditionAutomationRow]),
      getAutomation: vi.fn().mockResolvedValue(conditionAutomationDetail),
    });
    render(<AutomationsScreen client={client} onClose={onClose} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("{overdue} gt 0")).toBeTruthy());
    const conditionCard = screen
      .getByText("{overdue} gt 0")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect(conditionCard).toBeTruthy();

    await user.click(conditionCard);
    expect(conditionCard.style.border).toContain("1.5px");

    // First Escape deselects the card — the automation stays open.
    await user.keyboard("{Escape}");
    expect(conditionCard.style.border).not.toContain("1.5px");
    expect(screen.getByRole("button", { name: "Board" })).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();

    // Second Escape backs out of the automation (nothing selected now).
    await user.keyboard("{Escape}");
    expect(screen.getByText("Back to chat")).toBeTruthy();
  });

  it("clears the Board selection when navigating back to the index, so it never leaks into the next opened automation", async () => {
    const user = userEvent.setup();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([conditionAutomationRow, stubAutomationError]),
      getAutomation: vi.fn((id: string) =>
        Promise.resolve(id === "auto-branch" ? conditionAutomationDetail : stubAutomationError)
      ),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());

    const openButtons = screen.getAllByRole("button", { name: "Open automation" });
    await user.click(openButtons[0]);
    await waitFor(() => expect(screen.getByText("{overdue} gt 0")).toBeTruthy());
    const conditionCard = screen
      .getByText("{overdue} gt 0")
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(conditionCard);
    expect(conditionCard.style.border).toContain("1.5px");

    await user.click(screen.getByText("Automations"));
    await user.click(screen.getAllByRole("button", { name: "Open automation" })[1]);
    await waitFor(() =>
      expect(document.querySelectorAll("[data-automation-board-card]").length).toBeGreaterThan(0)
    );

    // The second automation's Board has nothing selected — no lingering ring
    // (no card carries the 1.5px selected-border).
    const cards = document.querySelectorAll("[data-automation-board-card]");
    expect(cards.length).toBeGreaterThan(0);
    for (const card of cards) {
      expect((card as HTMLElement).style.border).not.toContain("1.5px");
    }
  });

  it("regression guard: the Board renders strictly from the FETCHED detail, never from graph data sitting on the list row", async () => {
    // A deliberately "rogue" list response carrying graph data the REAL
    // list endpoint never returns (it's always lean — see
    // backend/api/automations.py `_automation_out`'s `include_graph` doc).
    // If the Board is ever wired straight off `automations` (list) state
    // again, this fixture makes that regression OBSERVABLE: the fetched
    // detail below is deliberately path-less, so "Overdue" must never
    // render, no matter what the list row carries.
    const user = userEvent.setup();
    const rogueListRow = conditionAutomationDetail;
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([rogueListRow]),
      getAutomation: vi.fn().mockResolvedValue(conditionAutomationRow), // lean — no edges/paths
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Open automation" }));
    expect(client.getAutomation).toHaveBeenCalledWith("auto-branch");
    await waitFor(() => expect(screen.getByText("{overdue} gt 0")).toBeTruthy());

    // The list row (never consulted for the Board) carries the "Overdue"
    // path — asserting it's absent proves the Board came from the fetched
    // detail, not from `automations` state.
    expect(screen.queryByText("Overdue")).toBeNull();
    // Same guard from the OTHER side: the condition card itself carries no
    // border-left, since the fetched (path-less) detail gives it no
    // membership at all.
    const conditionCard = screen
      .getByText("{overdue} gt 0")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect(conditionCard.style.borderLeft).toBe("");
  });
});

describe("AutomationsScreen — Board/Canvas toggle", () => {
  const canvasAutomationRow = {
    ...stubAutomation,
    id: "auto-canvas",
    display_name: "Invoice watch",
    steps: [
      // A distinct (unfetched) block_id for the trigger — falls back to
      // "trigger step" — so it never collides in text queries with the
      // action step's "Daily Digest" (both would otherwise share
      // block-1/stubBlock's display_name).
      { id: "step-trigger", block_id: "block-trigger-x", role: "trigger", position: 0, params: {} },
      { id: "step-action", block_id: "block-1", role: "action", position: 0, params: {} },
    ],
  };
  const canvasAutomationDetail = {
    ...canvasAutomationRow,
    edges: [
      { id: "e0", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null },
    ],
    paths: [],
  };

  function makeCanvasClient() {
    return makeClient({
      listAutomations: vi.fn().mockResolvedValue([canvasAutomationRow]),
      getAutomation: vi.fn().mockResolvedValue(canvasAutomationDetail),
    });
  }

  it("Board is the default view for a freshly opened automation", async () => {
    const user = userEvent.setup();
    render(<AutomationsScreen client={makeCanvasClient()} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Board" }).getAttribute("aria-pressed")).toBe(
        "true"
      )
    );
    expect(document.querySelector("[data-automation-canvas]")).toBeNull();
  });

  it("switches to the Canvas view on toggle click, rendering the same graph's nodes", async () => {
    const user = userEvent.setup();
    render(<AutomationsScreen client={makeCanvasClient()} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Canvas" }));
    expect(document.querySelector("[data-automation-canvas]")).toBeTruthy();
    expect(document.querySelector("[data-automation-board-card]")).toBeNull();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
  });

  it("preserves the selected step and its docked config panel across the view flip", async () => {
    const user = userEvent.setup();
    render(<AutomationsScreen client={makeCanvasClient()} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());

    // Scoped to the Board's card, not the config panel's own echo of the
    // same step title (both render "Daily Digest").
    const boardContainer = document.querySelector('[style*="grid-template-columns"]')
      ?.parentElement as HTMLElement;
    const boardCard = within(boardContainer)
      .getByText("Daily Digest")
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(boardCard);
    expect(screen.getByText("DO · ACTION")).toBeTruthy(); // the config panel's header

    await user.click(screen.getByRole("button", { name: "Canvas" }));
    // Selection carried over — the same step's node shows the selected ring
    // AND the config panel is still docked (view-agnostic).
    const canvasContainer = document.querySelector("[data-automation-canvas]") as HTMLElement;
    const canvasNode = within(canvasContainer)
      .getByText("Daily Digest")
      .closest("[data-automation-canvas-node]") as HTMLElement;
    expect(canvasNode.style.border).toContain("1.5px");
    expect(screen.getByText("DO · ACTION")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Board" }));
    const boardContainerAgain = document.querySelector('[style*="grid-template-columns"]')
      ?.parentElement as HTMLElement;
    const boardCardAgain = within(boardContainerAgain)
      .getByText("Daily Digest")
      .closest("[data-automation-board-card]") as HTMLElement;
    expect(boardCardAgain.style.border).toContain("1.5px");
    expect(screen.getByText("DO · ACTION")).toBeTruthy();
  });

  it("shows the zoom cluster only in Canvas view, clamped and wired to the toolbar buttons", async () => {
    const user = userEvent.setup();
    render(<AutomationsScreen client={makeCanvasClient()} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    expect(screen.queryByText("100%")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Canvas" }));
    expect(screen.getByText("100%")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(screen.getByText("110%")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Zoom out" }));
    await user.click(screen.getByRole("button", { name: "Zoom out" }));
    expect(screen.getByText("90%")).toBeTruthy();
  });

  it("resets to Board + default zoom when a DIFFERENT automation is opened", async () => {
    const user = userEvent.setup();
    const secondRow = { ...canvasAutomationRow, id: "auto-canvas-2", display_name: "Second one" };
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([canvasAutomationRow, secondRow]),
      getAutomation: vi.fn((id: string) =>
        Promise.resolve(
          id === "auto-canvas" ? canvasAutomationDetail : { ...canvasAutomationDetail, id }
        )
      ),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());

    const openButtons = screen.getAllByRole("button", { name: "Open automation" });
    await user.click(openButtons[0]);
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Canvas" }));
    expect(document.querySelector("[data-automation-canvas]")).toBeTruthy();

    await user.click(screen.getByText("Automations"));
    await user.click(screen.getAllByRole("button", { name: "Open automation" })[1]);
    await waitFor(() =>
      expect(document.querySelector("[data-automation-board-card]")).toBeTruthy()
    );
    expect(document.querySelector("[data-automation-canvas]")).toBeNull();
  });

  it("closing the block picker when switching to Canvas (no armed affordance exists there)", async () => {
    const user = userEvent.setup();
    render(<AutomationsScreen client={makeCanvasClient()} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("+ Step")).toBeTruthy());

    await user.click(screen.getByText("+ Step"));
    expect(screen.getByText("ADD A STEP")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Canvas" }));
    expect(screen.queryByText("ADD A STEP")).toBeNull();
  });
});

describe("AutomationsScreen — the draft + block picker", () => {
  const draftConditionBlock = {
    id: "condition-1",
    kind: "condition",
    subtype: "expression",
    display_name: "Check overdue",
    description: "Evaluate a condition",
    parameter_schema: {},
    max_autonomy: null,
  };

  const draftForEachBlock = {
    id: "foreach-1",
    kind: "for_each",
    subtype: "for_each",
    display_name: "For each invoice",
    description: "Loop over a list",
    parameter_schema: {},
    max_autonomy: null,
  };

  // `blocked_write_tools` is a real `AutomationBlockOut` field (see
  // `isPickerBlockWriteBlocked`'s docstring in automationBoardLogic.ts).
  // This fixture proves the picker's disabling wiring works end to end.
  const draftBlockedActionBlock = {
    id: "blocked-action-1",
    kind: "action",
    subtype: "ai_step",
    display_name: "Update Ledger",
    description: "Writes to the ledger",
    parameter_schema: {},
    max_autonomy: "read_only",
    blocked_write_tools: [{ server: "ledger", tool: "update", via: "skill", persona_name: null }],
  };

  const freshAutomation = {
    id: "auto-fresh",
    display_name: "Fresh Automation",
    enabled: true,
    status: "active",
    last_run_at: null,
    created_at: "2026-08-01T00:00:00Z",
    updated_at: "2026-08-01T00:00:00Z",
    steps: [
      {
        id: "step-trigger",
        block_id: stubScheduledBlock.id,
        role: "trigger",
        position: 0,
        params: { cron: "0 8 * * *" },
      },
    ],
    edges: [],
    paths: [],
  };

  function makeFullListAutomationBlocks(byKindOverrides: Record<string, unknown[]> = {}) {
    const byKind: Record<string, unknown[]> = {
      action: [stubBlock, draftBlockedActionBlock],
      trigger: [stubScheduledBlock, stubWebhookBlock],
      delivery: [stubDeliveryBlock],
      condition: [draftConditionBlock],
      for_each: [draftForEachBlock],
      ...byKindOverrides,
    };
    return vi.fn((kind?: string) => Promise.resolve(byKind[kind ?? "action"] ?? []));
  }

  function makeDraftClient(overrides: Record<string, unknown> = {}) {
    return {
      listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
      listAutomations: vi.fn().mockResolvedValue([freshAutomation]),
      listAutomationBlocks: makeFullListAutomationBlocks(),
      getAutomation: vi.fn().mockResolvedValue(freshAutomation),
      saveAutomationGraph: vi.fn(),
      createAutomation: vi.fn(),
      updateAutomation: vi.fn(),
      deleteAutomation: vi.fn(),
      runAutomation: vi.fn(),
      resumeAutomation: vi.fn(),
      rotateWebhookSecret: vi.fn(),
      ...overrides,
    } as unknown as Parameters<typeof AutomationsScreen>[0]["client"];
  }

  async function openFreshAutomation(user: ReturnType<typeof userEvent.setup>) {
    await waitFor(() => expect(screen.getByText("Fresh Automation")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
  }

  it("the '+' opens the picker scoped to its own stage group; picking a step block wires it from the sole trigger and marks the draft dirty", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    expect(screen.getByText("ACTIVE")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    expect(screen.getByText("ADD A STEP")).toBeTruthy();
    // Only DO's group is offered; the other stages' picker
    // headings are absent, while the Board's own plain column headers stay.
    expect(screen.getByText("ACTIONS · DO")).toBeTruthy();
    expect(screen.queryByText("TRIGGERS · WHEN")).toBeNull();
    expect(screen.queryByText("LOGIC · CHECK")).toBeNull();
    expect(screen.queryByText("DELIVERY · SEND")).toBeNull();
    expect(screen.getByText("WHEN")).toBeTruthy();
    expect(screen.getByText("CHECK")).toBeTruthy();
    expect(screen.getByText("SEND")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

    // Picker closed, new card rendered, draft is dirty.
    expect(screen.queryByText("ADD A STEP")).toBeNull();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
    expect(screen.getByText("EDITING")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled();
    expect(screen.getByText(/2 steps · 1 trigger · 0 deliveries/)).toBeTruthy();
  });

  it("a picked trigger gets no edge — a second WHEN card, still only one edge total (the original)", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByRole("button", { name: /Webhook/ }));

    expect(screen.getByText("EDITING")).toBeTruthy();
    expect(screen.getByText(/2 steps · 2 triggers · 0 deliveries/)).toBeTruthy();
  });

  it("a trigger block is not offered by a DIFFERENT column's '+'; picked from +Trigger it lands in WHEN", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    // SEND's "+" does not offer the trigger block.
    await user.click(screen.getByRole("button", { name: "+ Delivery" }));
    expect(screen.queryByRole("button", { name: /Webhook/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByRole("button", { name: /Webhook/ }));

    expect(screen.getByText(/2 steps · 2 triggers · 0 deliveries/)).toBeTruthy();
  });

  it("inserting a condition seeds two default paths whose outcome chips render immediately", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Check" }));
    await user.click(screen.getByRole("button", { name: /Check overdue/ }));

    expect(screen.getByText("yes → yes")).toBeTruthy();
    expect(screen.getByText("no → no")).toBeTruthy();
    // The paths bar picks the pair up too.
    expect(screen.getByText("PATHS")).toBeTruthy();
  });

  it("a write-blocked block renders visible-but-disabled with its caption and cannot be picked", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    const blockedRow = screen.getByRole("button", { name: /Update Ledger/ });
    expect(blockedRow).toBeDisabled();
    expect(screen.getByText("writes, automations can't write in this workspace")).toBeTruthy();

    await user.click(blockedRow);

    // Nothing happened — picker still open, draft still clean.
    expect(screen.getByText("ADD A STEP")).toBeTruthy();
    expect(screen.queryByText("EDITING")).toBeNull();
  });

  it("the search field filters picker rows by name/description", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.type(screen.getByLabelText("Search blocks"), "ledger");

    expect(screen.queryByText("Daily Digest")).toBeNull();
    expect(screen.getByText("Update Ledger")).toBeTruthy();
  });

  it("Save sends the draft + version, refreshes from the response on 200, and clears dirty", async () => {
    const user = userEvent.setup();
    const savedAutomation = {
      ...freshAutomation,
      updated_at: "2026-08-02T00:00:00Z",
      steps: [
        ...freshAutomation.steps,
        { id: "step-action", block_id: stubBlock.id, role: "action", position: 0, params: {} },
      ],
      edges: [
        { id: "e0", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null },
      ],
    };
    const saveFn = vi.fn().mockResolvedValue(savedAutomation);
    const client = makeDraftClient({ saveAutomationGraph: saveFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    expect(screen.getByText("EDITING")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Save" }));

    // Third arg is the admin-only confirm-flag `extra` —
    // `undefined` here since the employee composer's own Save never passes
    // one.
    expect(saveFn).toHaveBeenCalledWith(
      "auto-fresh",
      expect.objectContaining({ version: "2026-08-01T00:00:00Z" }),
      undefined
    );
    await waitFor(() => expect(screen.getByText("ACTIVE")).toBeTruthy());
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("Save 422 surfaces the validation-issue panel", async () => {
    const user = userEvent.setup();
    const issues = [
      {
        code: "no_runnable_steps",
        message: "Saving would leave this automation with nothing to run.",
        step_id: null,
      },
    ];
    const saveFn = vi.fn().mockRejectedValue(new AutomationGraphValidationError(issues));
    const client = makeDraftClient({ saveAutomationGraph: saveFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByText(/Couldn't save — 1 issue/)).toBeTruthy());
    expect(screen.getByText(/nothing to run/)).toBeTruthy();
    // The draft is untouched — still dirty, still showing the local edit.
    expect(screen.getByText("EDITING")).toBeTruthy();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
  });

  it("Save 409 offers a reload action; reloading refetches and drops the draft", async () => {
    const user = userEvent.setup();
    const reloaded = { ...freshAutomation, updated_at: "2026-08-05T00:00:00Z" };
    const getAutomationFn = vi
      .fn()
      .mockResolvedValueOnce(freshAutomation) // initial open
      .mockResolvedValueOnce(reloaded); // the reload-after-conflict fetch
    const client = makeDraftClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new ApiError(409, "changed elsewhere")),
      getAutomation: getAutomationFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByText(/changed elsewhere/)).toBeTruthy());

    // Reload confirms first — mirrors the
    // Discard confirm rather than silently destroying the local edit.
    await user.click(screen.getByRole("button", { name: "Reload" }));
    expect(screen.getByText(/discards your local changes/)).toBeTruthy();
    expect(getAutomationFn).toHaveBeenCalledTimes(1); // not yet — only the initial open

    await user.click(screen.getByRole("button", { name: "Reload" }));

    expect(getAutomationFn).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.queryByText(/changed elsewhere/)).toBeNull());
    expect(screen.queryByText("Daily Digest")).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("Save 409 Reload confirm: Cancel keeps the conflict banner and the local edit intact", async () => {
    const user = userEvent.setup();
    const getAutomationFn = vi.fn().mockResolvedValueOnce(freshAutomation);
    const client = makeDraftClient({
      saveAutomationGraph: vi.fn().mockRejectedValue(new ApiError(409, "changed elsewhere")),
      getAutomation: getAutomationFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByText(/changed elsewhere/)).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Reload" }));
    expect(screen.getByText(/discards your local changes/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(getAutomationFn).toHaveBeenCalledTimes(1); // never refetched
    expect(screen.queryByText(/discards your local changes/)).toBeNull();
    expect(screen.getByText(/changed elsewhere/)).toBeTruthy();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
  });

  it("backing out of a dirty draft confirms first; Cancel keeps editing", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    expect(screen.getByText("EDITING")).toBeTruthy();

    await user.click(screen.getByText("Automations"));
    expect(screen.getByText("Discard unsaved changes?")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("Discard unsaved changes?")).toBeNull();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
    expect(screen.getByText("EDITING")).toBeTruthy();
  });

  it("confirming Discard drops the draft and returns to the index/list view", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

    await user.click(screen.getByText("Automations"));
    await user.click(screen.getByRole("button", { name: "Discard" }));

    expect(screen.getByText("Back to chat")).toBeTruthy();

    // Re-opening shows the clean, unedited automation again.
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
    expect(screen.queryByText("Daily Digest")).toBeNull();
    expect(screen.getByText("ACTIVE")).toBeTruthy();
  });

  it("Escape on a dirty draft shows the discard confirm instead of backing out immediately; a second Escape cancels the confirm", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={onClose} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

    await user.keyboard("{Escape}");
    expect(screen.getByText("Discard unsaved changes?")).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(screen.queryByText("Discard unsaved changes?")).toBeNull();
    // Still open, still dirty — Escape on the confirm cancels it, doesn't discard.
    expect(screen.getByText("EDITING")).toBeTruthy();
    expect(screen.getByText("Daily Digest")).toBeTruthy();
  });

  it("Escape closes an open picker before doing anything else", async () => {
    const user = userEvent.setup();
    const client = makeDraftClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    expect(screen.getByText("ADD A STEP")).toBeTruthy();

    await user.keyboard("{Escape}");
    expect(screen.queryByText("ADD A STEP")).toBeNull();
    // Still on the Board, automation still open.
    expect(screen.getByText("WHEN")).toBeTruthy();
  });

  it("adding a webhook trigger and saving reveals the one-time secret via WebhookSecretReveal", async () => {
    const user = userEvent.setup();
    const saved = {
      ...freshAutomation,
      updated_at: "2026-08-02T00:00:00Z",
      steps: [
        ...freshAutomation.steps,
        {
          id: "step-webhook",
          block_id: stubWebhookBlock.id,
          role: "trigger",
          position: 1,
          params: {},
        },
      ],
      webhooks: [
        {
          step_id: "step-webhook",
          rotate_token: "step-webhook",
          step_name: "Webhook Trigger",
          url: "https://collhive.example/api/automations/webhooks/xyz",
          auth_mode: "token",
          signature_header: null,
          secret: "shown-once-secret",
        },
      ],
    };
    const client = makeDraftClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByRole("button", { name: /Webhook/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByText("shown-once-secret")).toBeTruthy());
    expect(screen.getByText("https://collhive.example/api/automations/webhooks/xyz")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toMatch(/shown only once/i);

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText("shown-once-secret")).toBeNull();
    // Back on the (now-clean) Board.
    expect(screen.getByText("WHEN")).toBeTruthy();
    expect(screen.getByText("ACTIVE")).toBeTruthy();
  });

  it("a composer save tells the host (onAutomationsChanged), so the live sidebar follows", async () => {
    const user = userEvent.setup();
    const onAutomationsChanged = vi.fn();
    const saved = { ...freshAutomation, updated_at: "2026-08-02T00:00:00Z" };
    const client = makeDraftClient({ saveAutomationGraph: vi.fn().mockResolvedValue(saved) });
    render(
      <AutomationsScreen
        client={client}
        onClose={vi.fn()}
        onAutomationsChanged={onAutomationsChanged}
      />
    );
    await openFreshAutomation(user);
    await user.click(screen.getByRole("button", { name: "+ Trigger" }));
    await user.click(screen.getByRole("button", { name: /Webhook/ }));
    expect(onAutomationsChanged).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalled());
  });

  it("adding a delivery/webhook step, filling Target URL, and saving reveals the one-time secret via WebhookSecretReveal", async () => {
    const user = userEvent.setup();
    const saved = {
      ...freshAutomation,
      updated_at: "2026-08-02T00:00:00Z",
      steps: [
        ...freshAutomation.steps,
        {
          id: "step-delivery-webhook",
          block_id: stubDeliveryWebhookBlock.id,
          role: "delivery",
          position: 1,
          params: {},
        },
      ],
      edges: [
        {
          id: "e0",
          from_step_id: "step-trigger",
          to_step_id: "step-delivery-webhook",
          outcome_key: null,
        },
      ],
      delivery_webhook_secret: "outbound-shown-once-secret",
      delivery_webhook_auth_type: "hmac",
      delivery_webhook_signature_header: "X-CollHive-Signature",
    };
    const saveFn = vi.fn().mockResolvedValue(saved);
    const client = makeDraftClient({
      listAutomationBlocks: makeFullListAutomationBlocks({
        delivery: [stubDeliveryBlock, stubDeliveryWebhookBlock],
      }),
      saveAutomationGraph: saveFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openFreshAutomation(user);

    // The picker's delivery/webhook block is insertable — no disable left
    // over from the retired unsupported_new_delivery_webhook_step 422.
    await user.click(screen.getByRole("button", { name: "+ Delivery" }));
    const pickRow = screen.getByRole("button", { name: /Webhook Delivery/ });
    expect(pickRow).not.toBeDisabled();
    await user.click(pickRow);

    const deliveryCard = screen
      .getByText("Webhook Delivery")
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(deliveryCard);
    expect(screen.getByText("SEND · DELIVERY")).toBeTruthy();

    // The Target URL field routes to delivery_webhook, not params.
    await user.type(screen.getByLabelText("Target URL"), "https://receiver.example.com/hook");
    await user.click(screen.getByRole("button", { name: "Save" }));

    const body = saveFn.mock.calls[0][1];
    const newStep = body.steps.find((s: { id: string }) => s.id !== "step-trigger");
    expect(newStep.delivery_webhook).toEqual({ target_url: "https://receiver.example.com/hook" });
    expect(newStep.params).toEqual({});

    // The one-time outbound reveal renders (direction="outbound" copy).
    await waitFor(() => expect(screen.getByText("outbound-shown-once-secret")).toBeTruthy());
    expect(screen.getByText("https://receiver.example.com/hook")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toMatch(/shown only once/i);
    expect(screen.getByText(/CollHive will POST each result to this URL/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText("outbound-shown-once-secret")).toBeNull();
    expect(screen.getByText("WHEN")).toBeTruthy();
  });

  it(
    "a save minting BOTH an inbound trigger-webhook and an outbound delivery-webhook sidecar reveals both, one after the other",
    async () => {
      const user = userEvent.setup();
      const saved = {
        ...freshAutomation,
        updated_at: "2026-08-02T00:00:00Z",
        steps: [
          ...freshAutomation.steps,
          {
            id: "step-webhook-trigger",
            block_id: stubWebhookBlock.id,
            role: "trigger",
            position: 1,
            params: {},
          },
          {
            id: "step-delivery-webhook",
            block_id: stubDeliveryWebhookBlock.id,
            role: "delivery",
            position: 1,
            params: {},
          },
        ],
        edges: [
          {
            id: "e0",
            from_step_id: "step-trigger",
            to_step_id: "step-delivery-webhook",
            outcome_key: null,
          },
        ],
        webhooks: [
          {
            step_id: "step-webhook-trigger",
            rotate_token: "step-webhook-trigger",
            step_name: "Webhook Trigger",
            url: "https://collhive.example/api/automations/webhooks/xyz",
            auth_mode: "token",
            signature_header: null,
            secret: "inbound-secret",
          },
        ],
        delivery_webhook_secret: "outbound-secret",
        delivery_webhook_auth_type: "token",
        delivery_webhook_signature_header: null,
      };
      const saveFn = vi.fn().mockResolvedValue(saved);
      const client = makeDraftClient({
        listAutomationBlocks: makeFullListAutomationBlocks({
          delivery: [stubDeliveryBlock, stubDeliveryWebhookBlock],
        }),
        saveAutomationGraph: saveFn,
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      // Search narrows each pick to exactly one row — both a trigger/webhook
      // AND a delivery/webhook block are in this test's catalogue, and their
      // titles ("Webhook" / "Webhook Delivery") both match a bare /Webhook/.
      await user.click(screen.getByRole("button", { name: "+ Trigger" }));
      await user.type(screen.getByLabelText("Search blocks"), "inbound HTTP call");
      await user.click(screen.getByRole("button", { name: /Webhook/ }));

      await user.click(screen.getByRole("button", { name: "+ Delivery" }));
      await user.type(screen.getByLabelText("Search blocks"), "outbound webhook");
      await user.click(screen.getByRole("button", { name: /Webhook Delivery/ }));
      const deliveryCard = screen
        .getByText("Webhook Delivery")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(deliveryCard);
      await user.type(screen.getByLabelText("Target URL"), "https://receiver.example.com/hook");

      await user.click(screen.getByRole("button", { name: "Save" }));

      // Inbound first.
      await waitFor(() => expect(screen.getByText("inbound-secret")).toBeTruthy());
      expect(screen.queryByText("outbound-secret")).toBeNull();

      // Done advances the queue to the outbound reveal, rather than dropping
      // straight back to the Board.
      await user.click(screen.getByRole("button", { name: "Done" }));
      await waitFor(() => expect(screen.getByText("outbound-secret")).toBeTruthy());
      expect(screen.queryByText("inbound-secret")).toBeNull();

      await user.click(screen.getByRole("button", { name: "Done" }));
      expect(screen.queryByText("outbound-secret")).toBeNull();
      expect(screen.getByText("WHEN")).toBeTruthy();
    },
    LONG_UI_WALK_TIMEOUT_MS
  );

  // A second pickable action block, distinct from `stubBlock` ("Daily
  // Digest"), so the anchor tests below can pick a NEW block without its
  // name colliding with an already-placed card's identical title.
  const otherActionBlock = {
    id: "block-other-action",
    kind: "action",
    subtype: "ai_step",
    display_name: "Weekly Roundup",
    description: "Second action block, used to disambiguate anchor tests",
    parameter_schema: {},
    max_autonomy: null,
  };

  describe("insertion anchor — the arm-time snapshot", () => {
    const freshAutomationWithAction = {
      ...freshAutomation,
      id: "auto-with-action",
      display_name: "Automation With Action",
      steps: [
        ...freshAutomation.steps,
        { id: "step-action", block_id: stubBlock.id, role: "action", position: 0, params: {} },
      ],
      edges: [
        { id: "e0", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null },
      ],
    };

    function makeAnchorClient(overrides: Record<string, unknown> = {}) {
      return makeDraftClient({
        listAutomations: vi.fn().mockResolvedValue([freshAutomationWithAction]),
        getAutomation: vi.fn().mockResolvedValue(freshAutomationWithAction),
        listAutomationBlocks: makeFullListAutomationBlocks({
          action: [stubBlock, otherActionBlock],
        }),
        ...overrides,
      });
    }

    async function openAnchorAutomation(user: ReturnType<typeof userEvent.setup>) {
      await waitFor(() => expect(screen.getByText("Automation With Action")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "Open automation" }));
      await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
    }

    function newlyInsertedStepId(body: { steps: { id: string }[] }, knownIds: string[]): string {
      const step = body.steps.find((s) => !knownIds.includes(s.id));
      expect(step).toBeTruthy();
      return (step as { id: string }).id;
    }

    it("order 1 — select a card, THEN arm, THEN pick: the edge anchors on the selected card, not the tail-fallback trigger", async () => {
      const user = userEvent.setup();
      const saveFn = vi.fn().mockResolvedValue(freshAutomationWithAction);
      const client = makeAnchorClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openAnchorAutomation(user);

      // Select the pre-existing action card — its own mousedown does NOT
      // deselect (it IS a card), so this selection sticks.
      await user.click(screen.getByText("Daily Digest"));

      // Arm DO's "+" — this is the SAME click whose own `mousedown` would,
      // pre-fix, have already deselected by the time a block is picked.
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Weekly Roundup/ }));

      await user.click(screen.getByRole("button", { name: "Save" }));

      const body = saveFn.mock.calls[0][1];
      const newStepId = newlyInsertedStepId(body, ["step-trigger", "step-action"]);
      expect(body.edges).toContainEqual(
        expect.objectContaining({ from_step_id: "step-action", to_step_id: newStepId })
      );
    });

    it("order 2 — arm with NOTHING selected, THEN select a card while the picker is open, THEN pick: the later selection does not retroactively become the anchor", async () => {
      const user = userEvent.setup();
      const saveFn = vi.fn().mockResolvedValue(freshAutomationWithAction);
      const client = makeAnchorClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openAnchorAutomation(user);

      // Arm first — nothing selected yet.
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      expect(screen.getByText("ADD A STEP")).toBeTruthy();

      // Select a card WHILE the picker stays open — must NOT retroactively
      // become the anchor for this already-armed pick (the anchor is
      // fixed at arm time). The picker's own action group also lists a
      // "Daily Digest" row now that it's open, so disambiguate by DOM order
      // — the Board (and its card) renders before the docked picker.
      await user.click(screen.getAllByText("Daily Digest")[0]);

      await user.click(screen.getByRole("button", { name: /Weekly Roundup/ }));
      await user.click(screen.getByRole("button", { name: "Save" }));

      const body = saveFn.mock.calls[0][1];
      const newStepId = newlyInsertedStepId(body, ["step-trigger", "step-action"]);
      // Nothing was selected AT ARM time, so this falls back to the tail
      // rule: DO's own column is skipped (that's the new step's own
      // column), CHECK is empty, WHEN's tail is the trigger.
      expect(body.edges).toContainEqual(
        expect.objectContaining({ from_step_id: "step-trigger", to_step_id: newStepId })
      );
    });
  });

  describe("insertion anchor excludes for_each body steps", () => {
    const freshAutomationWithLoop = {
      ...freshAutomation,
      id: "auto-with-loop",
      display_name: "Loop Automation",
      steps: [
        ...freshAutomation.steps,
        {
          id: "step-loop",
          block_id: draftForEachBlock.id,
          role: "for_each",
          position: 0,
          params: {},
        },
        {
          id: "step-body",
          block_id: stubBlock.id,
          role: "action",
          position: 0,
          params: {},
          container_step_id: "step-loop",
        },
      ],
      edges: [
        { id: "e0", from_step_id: "step-trigger", to_step_id: "step-loop", outcome_key: null },
      ],
    };

    it("selecting a for_each BODY step, then inserting a delivery, anchors on the loop container — never the body step", async () => {
      const user = userEvent.setup();
      const saveFn = vi.fn().mockResolvedValue(freshAutomationWithLoop);
      const client = makeDraftClient({
        listAutomations: vi.fn().mockResolvedValue([freshAutomationWithLoop]),
        getAutomation: vi.fn().mockResolvedValue(freshAutomationWithLoop),
        saveAutomationGraph: saveFn,
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await waitFor(() => expect(screen.getByText("Loop Automation")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "Open automation" }));
      await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

      // Select the body step's card — it renders in the DO column like any
      // other action step (containment is a visual/logical marker only).
      await user.click(screen.getByText("Daily Digest"));

      await user.click(screen.getByRole("button", { name: "+ Delivery" }));
      await user.click(screen.getByRole("button", { name: /Chat Delivery/ }));
      await user.click(screen.getByRole("button", { name: "Save" }));

      const body = saveFn.mock.calls[0][1];
      const newStep = body.steps.find(
        (s: { id: string }) => !["step-trigger", "step-loop", "step-body"].includes(s.id)
      );
      expect(newStep).toBeTruthy();
      expect(body.edges).toContainEqual(
        expect.objectContaining({ from_step_id: "step-loop", to_step_id: newStep.id })
      );
      // And never wired from the excluded body step.
      expect(body.edges).not.toContainEqual(expect.objectContaining({ from_step_id: "step-body" }));
    });
  });

  describe("freeze editing while a save is in flight", () => {
    it("disables every column's '+' and an already-open picker's rows while saving; nothing is lost once the save resolves", async () => {
      const user = userEvent.setup();
      let resolveSave: (v: unknown) => void = () => {};
      const saveFn = vi.fn(
        (_id: string, _body: unknown) =>
          new Promise((resolve) => {
            resolveSave = resolve;
          })
      );
      const savedAutomation = {
        ...freshAutomation,
        updated_at: "2026-08-02T00:00:00Z",
        steps: [
          ...freshAutomation.steps,
          { id: "step-action", block_id: stubBlock.id, role: "action", position: 0, params: {} },
        ],
        edges: [
          { id: "e0", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null },
        ],
      };
      const client = makeDraftClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      // Make a dirty edit so Save is enabled.
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

      // Re-arm a DIFFERENT column WITHOUT picking, so the picker is still
      // open when Save fires.
      await user.click(screen.getByRole("button", { name: "+ Trigger" }));
      expect(screen.getByText("ADD A TRIGGER")).toBeTruthy();

      await user.click(screen.getByRole("button", { name: "Save" }));

      // Every "+" is disabled while saving.
      expect(screen.getByRole("button", { name: "+ Trigger" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "+ Check" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "+ Step" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "+ Delivery" })).toBeDisabled();

      // The still-open picker's rows are frozen too — a pick can't slip in
      // after `save()` already captured its request body from the draft.
      const webhookRow = screen.getByRole("button", { name: /Webhook/ });
      expect(webhookRow).toBeDisabled();
      await user.click(webhookRow);
      expect(saveFn).toHaveBeenCalledTimes(1); // still just the one save call

      resolveSave(savedAutomation);
      await waitFor(() => expect(screen.getByText("ACTIVE")).toBeTruthy());
      // Nothing lost: only the ONE step added before Save actually landed
      // (the picker's own action group still lists a "Daily Digest" row
      // too, hence `getAllByText` rather than an exact-one assertion).
      expect(screen.getAllByText("Daily Digest").length).toBeGreaterThan(0);
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
      const body = saveFn.mock.calls[0][1] as { steps: unknown[] };
      expect(body.steps).toHaveLength(2); // trigger + the one action, no webhook
    });
  });

  describe("the one-time webhook secret does not leak across automations", () => {
    it("saving A's webhook secret, backing out without 'Done', then opening B shows no reveal", async () => {
      const user = userEvent.setup();
      const automationA = { ...freshAutomation, id: "auto-a", display_name: "Automation A" };
      const automationB = {
        ...freshAutomation,
        id: "auto-b",
        display_name: "Automation B",
        steps: [
          {
            id: "b-step-trigger",
            block_id: stubScheduledBlock.id,
            role: "trigger",
            position: 0,
            params: { cron: "0 9 * * *" },
          },
        ],
      };
      const savedA = {
        ...automationA,
        updated_at: "2026-08-02T00:00:00Z",
        steps: [
          ...automationA.steps,
          {
            id: "a-step-webhook",
            block_id: stubWebhookBlock.id,
            role: "trigger",
            position: 1,
            params: {},
          },
        ],
        webhooks: [
          {
            step_id: "a-step-webhook",
            rotate_token: "a-step-webhook",
            step_name: "Webhook Trigger",
            url: "https://collhive.example/api/automations/webhooks/leak-test",
            auth_mode: "token",
            signature_header: null,
            secret: "should-not-leak",
          },
        ],
      };
      const getAutomationFn = vi.fn((id: string) =>
        Promise.resolve(id === "auto-a" ? automationA : automationB)
      );
      const client = makeDraftClient({
        listAutomations: vi.fn().mockResolvedValue([automationA, automationB]),
        getAutomation: getAutomationFn,
        saveAutomationGraph: vi.fn().mockResolvedValue(savedA),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);

      await waitFor(() => expect(screen.getByText("Automation A")).toBeTruthy());
      const openButtons = screen.getAllByRole("button", { name: "Open automation" });
      await user.click(openButtons[0]);
      await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

      await user.click(screen.getByRole("button", { name: "+ Trigger" }));
      await user.click(screen.getByRole("button", { name: /Webhook/ }));
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.getByText("should-not-leak")).toBeTruthy());

      // Back out WITHOUT clicking "Done" — the draft is clean post-save, so
      // this backs out immediately with no discard confirm.
      await user.click(screen.getByText("Automations"));
      await waitFor(() => expect(screen.getByText("Automation B")).toBeTruthy());

      const reopenButtons = screen.getAllByRole("button", { name: "Open automation" });
      await user.click(reopenButtons[1]);
      await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

      expect(screen.queryByText("should-not-leak")).toBeNull();
      expect(screen.getByText("Automation B")).toBeTruthy();
    });
  });

  describe("stale saveError is cleared by further edits", () => {
    it("inserting a step after a 422 clears the stale validation panel", async () => {
      const user = userEvent.setup();
      const issues = [
        { code: "no_runnable_steps", message: "Saving would leave nothing to run.", step_id: null },
      ];
      const saveFn = vi.fn().mockRejectedValue(new AutomationGraphValidationError(issues));
      const client = makeDraftClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.getByText(/Couldn't save/)).toBeTruthy());

      // A further edit — the panel describes a draft that no longer exists.
      await user.click(screen.getByRole("button", { name: "+ Delivery" }));
      await user.click(screen.getByRole("button", { name: /Chat Delivery/ }));

      expect(screen.queryByText(/Couldn't save/)).toBeNull();
    });
  });

  describe("picker fidelity", () => {
    it("group headings use the mock's dual labels, one per column's picker", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      const labels = [
        ["+ Trigger", "TRIGGERS · WHEN"],
        ["+ Check", "LOGIC · CHECK"],
        ["+ Step", "ACTIONS · DO"],
        ["+ Delivery", "DELIVERY · SEND"],
      ] as const;
      for (const [button, label] of labels) {
        await user.click(screen.getByRole("button", { name: button }));
        expect(screen.getByText(label)).toBeTruthy();
        for (const [, other] of labels) {
          if (other !== label) expect(screen.queryByText(other)).toBeNull();
        }
      }
    });

    it("a row's title uses weight 500 and the composer-text token", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Step" }));
      const title = screen.getByText("Daily Digest");

      expect(title.style.fontWeight).toBe("500");
      expect(title.style.color).toBe("var(--color-composer-text)");
    });

    it("a write-blocked row's kind glyph renders the danger token", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Step" }));
      const blockedRow = screen.getByRole("button", { name: /Update Ledger/ });
      const glyph = blockedRow.querySelector("span")?.firstElementChild as HTMLElement;

      expect(glyph).toBeTruthy();
      expect(glyph.style.background).toBe("var(--color-composer-danger)");
    });

    it("the picker's close control is 13px, text-faint", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Step" }));
      const closeBtn = screen.getByRole("button", { name: "Close block picker" });

      expect(closeBtn.style.fontSize).toBe("13px");
      expect(closeBtn.style.color).toBe("var(--color-composer-text-faint)");
    });
  });

  describe("the step config panel", () => {
    it("selecting a card opens the config panel in the docked slot; arming a column takes priority over it", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      const triggerCard = screen
        .getByText("Scheduled")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(triggerCard);

      expect(screen.getByText("WHEN · TRIGGER")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Done" })).toBeTruthy();
      expect(screen.queryByText("ADD A STEP")).toBeNull();

      // One docked slot, two occupants: arming a column while a card is
      // selected shows the picker INSTEAD of the config panel.
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      expect(screen.getByText("ADD A STEP")).toBeTruthy();
      expect(screen.queryByText("WHEN · TRIGGER")).toBeNull();
    });

    it("Done closes the panel and deselects the card", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      const triggerCard = screen
        .getByText("Scheduled")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(triggerCard);
      expect(triggerCard.style.border).toContain("1.5px");

      await user.click(screen.getByRole("button", { name: "Done" }));

      expect(triggerCard.style.border).not.toContain("1.5px");
      expect(screen.queryByText("WHEN · TRIGGER")).toBeNull();
    });

    it("editing a generic param field flows into the draft and the PUT payload", async () => {
      const user = userEvent.setup();
      const savedAutomation = { ...freshAutomation, updated_at: "2026-08-02T00:00:00Z" };
      const saveFn = vi.fn().mockResolvedValue(savedAutomation);
      const client = makeDraftClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

      const actionCard = screen
        .getByText("Daily Digest")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(actionCard);
      expect(screen.getByText("DO · ACTION")).toBeTruthy();

      const focusField = document.getElementById("param-focus") as HTMLInputElement;
      await user.type(focusField, "sales");

      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(saveFn).toHaveBeenCalled();
      const payload = saveFn.mock.calls[0][1];
      const actionStep = payload.steps.find((s: { role: string }) => s.role === "action");
      expect(actionStep.params).toEqual({ focus: "sales" });
    });

    it("the residual erasure: insert a condition, fill left/operator/right in the form, save succeeds", async () => {
      const user = userEvent.setup();
      const savedAutomation = { ...freshAutomation, updated_at: "2026-08-02T00:00:00Z" };
      const saveFn = vi.fn().mockResolvedValue(savedAutomation);
      const client = makeDraftClient({
        saveAutomationGraph: saveFn,
        listAutomationBlocks: makeFullListAutomationBlocks({
          condition: [{ ...draftConditionBlock, condition_operators: ["gt", "lt", "eq"] }],
        }),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Check" }));
      await user.click(screen.getByRole("button", { name: /Check overdue/ }));

      const conditionCard = screen
        .getByText("Check overdue")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(conditionCard);
      expect(screen.getByText("CHECK · CONDITION")).toBeTruthy();

      // A single fireEvent.change for the braced value (curly braces are
      // user-event's own escape syntax for special keys, and typing them
      // char-by-char isn't the point of this test — it's proving the
      // panel's own field wiring reaches the draft, already covered
      // char-by-char in AutomationStepConfigPanel.test.tsx).
      fireEvent.change(screen.getByLabelText("Value"), { target: { value: "{overdue}" } });
      await user.selectOptions(screen.getByLabelText("Operator"), "gt");
      await user.type(screen.getByLabelText(/Compare against/), "0");

      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(saveFn).toHaveBeenCalled();
      const payload = saveFn.mock.calls[0][1];
      const conditionStep = payload.steps.find((s: { role: string }) => s.role === "condition");
      expect(conditionStep.params).toEqual({ left_ref: "{overdue}", operator: "gt", right: "0" });
    });

    it("422 card+field pinning: a marker pins to the offending card, and selecting it moves the message from the panel list to its field", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient({
        saveAutomationGraph: vi.fn(
          (_id: string, body: { steps: { id: string; role: string }[] }) => {
            const conditionStepId = body.steps.find((s) => s.role === "condition")?.id as string;
            return Promise.reject(
              new AutomationGraphValidationError([
                {
                  code: "missing_condition_left_ref",
                  message: "A condition step must set params.left_ref.",
                  step_id: conditionStepId,
                },
              ])
            );
          }
        ),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Check" }));
      await user.click(screen.getByRole("button", { name: /Check overdue/ }));
      await user.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() => expect(screen.getByText(/Couldn't save/)).toBeTruthy());
      // Before selection, the panel-level list still shows it — card-title-
      // prefixed, same as any other unpinned issue (formatGraphIssueMessage).
      expect(
        screen.getByText("Check overdue: A condition step must set params.left_ref.")
      ).toBeTruthy();
      expect(screen.getAllByTitle("This step has a validation issue")).toHaveLength(1);

      // Selecting the offending card pins the message to its field (per the
      // code -> field mapping table) and removes it from the panel-level
      // list — never shown in both places at once.
      const conditionCard = screen
        .getByText("Check overdue")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(conditionCard);

      expect(screen.queryByText(/Couldn't save/)).toBeNull();
      expect(screen.getByText("A condition step must set params.left_ref.")).toBeTruthy();
    });

    // -------------------------------------------------------------------
    // The panel's internal field-focus state
    // must not survive across a card switch.
    // -------------------------------------------------------------------

    it("selecting a different card resets the panel's field-focus state (no stale-key hint-chip insert)", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Check" }));
      await user.click(screen.getByRole("button", { name: /Check overdue/ }));
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

      // Select the CONDITION card first — its default focused field is
      // "left_ref" (see AutomationStepConfigPanel's defaultFieldKey).
      const conditionCard = screen
        .getByText("Check overdue")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(conditionCard);
      expect(screen.getByText("CHECK · CONDITION")).toBeTruthy();

      // Now select the ACTION card. Its own default field is "focus" — but
      // only if the panel's internal state was actually reset for this new
      // step. A stale "left_ref" (carried over from the condition) would
      // insert into a key the action step's schema doesn't even declare,
      // leaving "focus" untouched.
      //
      // `getAllByText` + a Board-card filter: the selected
      // condition's own fan-in editor now ALSO renders "Daily Digest" as a
      // checkbox label (an eligible upstream source), so the plain card
      // title is no longer the only match on screen.
      const actionCard = screen
        .getAllByText("Daily Digest")
        .map((el) => el.closest("[data-automation-board-card]"))
        .find((el): el is HTMLElement => el !== null);
      await user.click(actionCard as HTMLElement);
      expect(screen.getByText("DO · ACTION")).toBeTruthy();

      await user.click(screen.getByRole("button", { name: "{trigger}" }));

      const focusField = document.getElementById("param-focus") as HTMLInputElement;
      expect(focusField.value).toBe("{trigger}");
    });

    // -------------------------------------------------------------------
    // Save must not deselect/close the panel.
    // -------------------------------------------------------------------

    it("clicking Save does not deselect the card or close the config panel; a 422 pins to the still-open panel's field", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient({
        saveAutomationGraph: vi.fn(
          (_id: string, body: { steps: { id: string; role: string }[] }) => {
            const conditionStepId = body.steps.find((s) => s.role === "condition")?.id as string;
            return Promise.reject(
              new AutomationGraphValidationError([
                {
                  code: "missing_condition_left_ref",
                  message: "A condition step must set params.left_ref.",
                  step_id: conditionStepId,
                },
              ])
            );
          }
        ),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Check" }));
      await user.click(screen.getByRole("button", { name: /Check overdue/ }));

      const conditionCard = screen
        .getByText("Check overdue")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(conditionCard);
      expect(conditionCard.style.border).toContain("1.5px");

      await user.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() =>
        expect(screen.getByText("A condition step must set params.left_ref.")).toBeTruthy()
      );
      // The card is STILL selected and the panel is STILL open, showing the
      // pinned field message directly — Save never deselected it, so there
      // is no panel-level "Couldn't save" list to fall back to instead.
      expect(conditionCard.style.border).toContain("1.5px");
      expect(screen.getByText("CHECK · CONDITION")).toBeTruthy();
      expect(screen.queryByText(/Couldn't save/)).toBeNull();
    });

    // -------------------------------------------------------------------
    // Triggers get output_key; the declutter
    // guard keeps an issue visible when its mapped field isn't rendered.
    // -------------------------------------------------------------------

    it("a trigger step shows the output_key field", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient();
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      const triggerCard = screen
        .getByText("Scheduled")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(triggerCard);

      expect(screen.getByLabelText("Output key (optional)")).toBeTruthy();
    });

    it("the declutter guard: an issue mapped to a field the panel doesn't render for this role stays in the panel-level list", async () => {
      // `output_key` is no longer a repro for this
      // (every role renders it now), so this uses a field
      // that's STILL genuinely unrendered for a delivery step: `left_ref`
      // only ever exists on a condition's own special-cased body, and
      // delivery's schema (`stubDeliveryBlock`) has no such property either
      // way — `missing_condition_left_ref` maps to "left_ref" but the panel
      // has nowhere to pin it for this role.
      const user = userEvent.setup();
      const client = makeDraftClient({
        saveAutomationGraph: vi.fn(
          (_id: string, body: { steps: { id: string; role: string }[] }) => {
            const deliveryStepId = body.steps.find((s) => s.role === "delivery")?.id as string;
            return Promise.reject(
              new AutomationGraphValidationError([
                {
                  code: "missing_condition_left_ref",
                  message: "boom-delivery-left-ref",
                  step_id: deliveryStepId,
                },
              ])
            );
          }
        ),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Delivery" }));
      await user.click(screen.getByRole("button", { name: /Chat Delivery/ }));

      const deliveryCard = screen
        .getByText("Chat Delivery")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(deliveryCard);
      await user.click(screen.getByRole("button", { name: "Save" }));

      // Delivery renders NO left_ref field — `missing_condition_left_ref`
      // maps to "left_ref", but the guard must keep the issue in the
      // panel-level list rather than pinning it to a field that doesn't
      // exist, where it would vanish nowhere.
      await waitFor(() => expect(screen.getByText(/boom-delivery-left-ref/)).toBeTruthy());
      expect(screen.queryByLabelText("Value")).toBeNull();
    });

    // -------------------------------------------------------------------
    // An empty-string field value must DELETE
    // the key, never ship as "".
    // -------------------------------------------------------------------

    it("clearing interval_seconds on a seeded scheduled trigger removes the key; the PUT payload carries only cron", async () => {
      const user = userEvent.setup();
      const scheduledBlockWithSchema = {
        id: "trigger-scheduled-schema-1",
        kind: "trigger",
        subtype: "scheduled",
        display_name: "Scheduled",
        description: "Run this automation on a schedule.",
        parameter_schema: {
          type: "object",
          properties: {
            cron: { type: "string", title: "Cron" },
            interval_seconds: { type: "integer", title: "Interval (s)" },
          },
        },
        max_autonomy: null,
      };
      const seededAutomation = {
        id: "auto-seeded",
        display_name: "Seeded Automation",
        enabled: true,
        status: "active",
        last_run_at: null,
        created_at: "2026-08-01T00:00:00Z",
        updated_at: "2026-08-01T00:00:00Z",
        steps: [
          {
            id: "step-trigger",
            block_id: scheduledBlockWithSchema.id,
            role: "trigger",
            position: 0,
            params: { cron: "0 8 * * *", interval_seconds: 300 },
          },
        ],
        edges: [],
        paths: [],
      };
      const saveFn = vi.fn().mockResolvedValue(seededAutomation);
      const client = makeClient({
        listAutomations: vi.fn().mockResolvedValue([seededAutomation]),
        listAutomationBlocks: vi.fn((kind?: string) =>
          Promise.resolve(kind === "trigger" ? [scheduledBlockWithSchema] : [])
        ),
        getAutomation: vi.fn().mockResolvedValue(seededAutomation),
        saveAutomationGraph: saveFn,
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await waitFor(() => expect(screen.getByText("Seeded Automation")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "Open automation" }));

      const triggerCard = await screen.findByText("Scheduled");
      await user.click(triggerCard.closest("[data-automation-board-card]") as HTMLElement);

      // Interval wins over cron, so the editor opens on "every N"; moving it
      // to a Daily schedule must drop interval_seconds from the saved params
      // (not ship it as an empty string).
      const repeat = await screen.findByLabelText("Repeat");
      expect((repeat as HTMLSelectElement).value).toBe("interval");
      fireEvent.change(repeat, { target: { value: "daily" } });

      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(saveFn).toHaveBeenCalled();
      const payload = saveFn.mock.calls[0][1];
      const triggerStep = payload.steps.find((s: { role: string }) => s.role === "trigger");
      expect(triggerStep.params).toEqual({ cron: "0 8 * * *", timezone: "UTC" });
      expect(triggerStep.params).not.toHaveProperty("interval_seconds");
    });

    it("an invalid schedule keeps Save disabled after the trigger step is deselected", async () => {
      const user = userEvent.setup();
      const block = {
        id: "trigger-sched-1",
        kind: "trigger",
        subtype: "scheduled",
        display_name: "Scheduled",
        description: "",
        parameter_schema: { type: "object", properties: {} },
        max_autonomy: null,
      };
      const automation = {
        id: "auto-sched",
        display_name: "Sched Automation",
        enabled: true,
        status: "active",
        last_run_at: null,
        created_at: "2026-08-01T00:00:00Z",
        updated_at: "2026-08-01T00:00:00Z",
        steps: [
          {
            id: "step-trigger",
            block_id: block.id,
            role: "trigger",
            position: 0,
            params: { cron: "0 8 * * *", timezone: "UTC" },
          },
        ],
        edges: [],
        paths: [],
      };
      const client = makeClient({
        listAutomations: vi.fn().mockResolvedValue([automation]),
        listAutomationBlocks: vi.fn((kind?: string) =>
          Promise.resolve(kind === "trigger" ? [block] : [])
        ),
        getAutomation: vi.fn().mockResolvedValue(automation),
        previewSchedule: vi.fn((body: { cron: string }) =>
          Promise.resolve(
            body.cron === "bad"
              ? { valid: false, error: "Not a valid cron" }
              : { valid: true, summary: "ok", next_runs: [] }
          )
        ),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await waitFor(() => expect(screen.getByText("Sched Automation")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "Open automation" }));
      const card = await screen.findByText("Scheduled");
      await user.click(card.closest("[data-automation-board-card]") as HTMLElement);

      fireEvent.change(await screen.findByLabelText("Repeat"), { target: { value: "custom" } });
      fireEvent.change(screen.getByLabelText("Cron expression"), { target: { value: "bad" } });
      await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not a valid cron"));
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

      // Deselect the step: its editor unmounts, Save must stay blocked.
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByLabelText("Cron expression")).toBeNull());
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    });

    it("a preview still in flight does not keep Save blocked once the step is deselected", async () => {
      const user = userEvent.setup();
      const block = {
        id: "trigger-sched-2",
        kind: "trigger",
        subtype: "scheduled",
        display_name: "Scheduled",
        description: "",
        parameter_schema: { type: "object", properties: {} },
        max_autonomy: null,
      };
      const automation = {
        id: "auto-sched-2",
        display_name: "Pending Automation",
        enabled: true,
        status: "active",
        last_run_at: null,
        created_at: "2026-08-01T00:00:00Z",
        updated_at: "2026-08-01T00:00:00Z",
        steps: [
          {
            id: "step-trigger",
            block_id: block.id,
            role: "trigger",
            position: 0,
            params: { cron: "0 8 * * *", timezone: "UTC" },
          },
        ],
        edges: [],
        paths: [],
      };
      const client = makeClient({
        listAutomations: vi.fn().mockResolvedValue([automation]),
        listAutomationBlocks: vi.fn((kind?: string) =>
          Promise.resolve(kind === "trigger" ? [block] : [])
        ),
        getAutomation: vi.fn().mockResolvedValue(automation),
        // never answers: the preview stays in flight
        previewSchedule: vi.fn(() => new Promise(() => {})),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await waitFor(() => expect(screen.getByText("Pending Automation")).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "Open automation" }));
      const card = await screen.findByText("Scheduled");
      await user.click(card.closest("[data-automation-board-card]") as HTMLElement);

      fireEvent.change(await screen.findByLabelText("Time", { exact: true }), {
        target: { value: "10:00" },
      });
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByLabelText("Repeat")).toBeNull());
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    });

    it("clearing an already-set for_each item_cap un-sets it (does not ship item_cap: '')", async () => {
      const user = userEvent.setup();
      const savedAutomation = { ...freshAutomation, updated_at: "2026-08-02T00:00:00Z" };
      const saveFn = vi.fn().mockResolvedValue(savedAutomation);
      const client = makeDraftClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Check" }));
      await user.click(screen.getByRole("button", { name: /For each invoice/ }));

      const loopCard = screen
        .getByText("For each invoice")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(loopCard);
      expect(screen.getByText("CHECK · FOR EACH")).toBeTruthy();

      const itemCapField = screen.getByLabelText("Stop after") as HTMLInputElement;
      fireEvent.change(itemCapField, { target: { value: "5" } });
      expect(itemCapField.value).toBe("5");
      fireEvent.change(itemCapField, { target: { value: "" } });

      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(saveFn).toHaveBeenCalled();
      const payload = saveFn.mock.calls[0][1];
      const loopStep = payload.steps.find((s: { role: string }) => s.role === "for_each");
      expect(loopStep.params).not.toHaveProperty("item_cap");
    });

    it("clearing a required schema param omits the key from the payload; a resulting 422 still surfaces via the issues panel", async () => {
      const user = userEvent.setup();
      const client = makeDraftClient({
        saveAutomationGraph: vi
          .fn()
          .mockRejectedValue(
            new AutomationGraphValidationError([
              { code: "missing_required_param", message: "focus is required.", step_id: null },
            ])
          ),
      });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openFreshAutomation(user);

      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

      const actionCard = screen
        .getByText("Daily Digest")
        .closest("[data-automation-board-card]") as HTMLElement;
      await user.click(actionCard);

      const focusField = document.getElementById("param-focus") as HTMLInputElement;
      await user.type(focusField, "sales");
      await user.clear(focusField);

      await user.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() => expect(screen.getByText("focus is required.")).toBeTruthy());
    });
  });
});

// ---------------------------------------------------------------------------
// wiring + structural ops (SPEC)
// ---------------------------------------------------------------------------

describe("AutomationsScreen — wiring + structural ops", () => {
  const wiringScheduledBlock = {
    id: "wiring-trigger",
    kind: "trigger",
    subtype: "scheduled",
    display_name: "Scheduled",
    description: null,
    parameter_schema: {},
    max_autonomy: null,
  };
  const wiringConditionBlock = {
    id: "wiring-condition",
    kind: "condition",
    subtype: "expression",
    display_name: "Check overdue",
    description: null,
    parameter_schema: {},
    condition_operators: ["gt", "lt", "eq"],
    max_autonomy: null,
  };
  const wiringForEachBlock = {
    id: "wiring-for-each",
    kind: "for_each",
    subtype: "for_each",
    display_name: "For each invoice",
    description: null,
    parameter_schema: {},
    max_autonomy: null,
  };
  const wiringYesBlock = {
    id: "wiring-yes-action",
    kind: "action",
    subtype: "ai_step",
    display_name: "Yes handler",
    description: null,
    parameter_schema: {},
    max_autonomy: null,
  };
  const wiringNoBlock = {
    id: "wiring-no-action",
    kind: "action",
    subtype: "ai_step",
    display_name: "No handler",
    description: null,
    parameter_schema: {},
    max_autonomy: null,
  };
  const wiringDeliveryBlock = {
    id: "wiring-delivery",
    kind: "delivery",
    subtype: "chat",
    display_name: "Chat Delivery",
    description: null,
    parameter_schema: {},
    max_autonomy: null,
  };

  const wiringFreshAutomation = {
    id: "auto-wiring",
    display_name: "Invoice watch",
    enabled: true,
    status: "active",
    last_run_at: null,
    created_at: "2026-08-01T00:00:00Z",
    updated_at: "2026-08-01T00:00:00Z",
    steps: [
      {
        id: "step-trigger",
        block_id: wiringScheduledBlock.id,
        role: "trigger",
        position: 0,
        params: { cron: "0 8 * * *" },
      },
    ],
    edges: [],
    paths: [],
  };

  function wiringListAutomationBlocks(byKindOverrides: Record<string, unknown[]> = {}) {
    const byKind: Record<string, unknown[]> = {
      action: [wiringYesBlock, wiringNoBlock],
      trigger: [wiringScheduledBlock],
      delivery: [wiringDeliveryBlock],
      condition: [wiringConditionBlock],
      for_each: [wiringForEachBlock],
      ...byKindOverrides,
    };
    return vi.fn((kind?: string) => Promise.resolve(byKind[kind ?? "action"] ?? []));
  }

  function makeP3cClient(overrides: Record<string, unknown> = {}) {
    return {
      listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
      listAutomations: vi.fn().mockResolvedValue([wiringFreshAutomation]),
      listAutomationBlocks: wiringListAutomationBlocks(),
      getAutomation: vi.fn().mockResolvedValue(wiringFreshAutomation),
      saveAutomationGraph: vi.fn(),
      createAutomation: vi.fn(),
      updateAutomation: vi.fn(),
      deleteAutomation: vi.fn(),
      runAutomation: vi.fn(),
      resumeAutomation: vi.fn(),
      rotateWebhookSecret: vi.fn(),
      ...overrides,
    } as unknown as Parameters<typeof AutomationsScreen>[0]["client"];
  }

  async function openP3cAutomation(user: ReturnType<typeof userEvent.setup>) {
    await waitFor(() => expect(screen.getByText("Invoice watch")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
  }

  // `getAllByText` + a Board-card filter, not `getByText`:
  // once the fan-in editor/branch editor render, a step's title text is no
  // longer unique on screen — it also appears as a checkbox/chip label.
  function boardCard(text: string): HTMLElement {
    const match = screen
      .getAllByText(text)
      .map((el) => el.closest("[data-automation-board-card]"))
      .find((el): el is HTMLElement => el !== null);
    if (!match) throw new Error(`No board card found with text "${text}"`);
    return match;
  }

  it("the branch editor updates outcome_key live, reflected on the Board as a border color", async () => {
    const user = userEvent.setup();
    const client = makeP3cClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openP3cAutomation(user);

    // Add the condition, wired from the trigger (nothing selected).
    await user.click(screen.getByRole("button", { name: "+ Check" }));
    await user.click(screen.getByRole("button", { name: /Check overdue/ }));
    const conditionCard = boardCard("Check overdue");
    await user.click(conditionCard);

    // Add an action anchored FROM the selected condition.
    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Yes handler/ }));
    const yesCard = boardCard("Yes handler");

    // Fresh from insertion this edge is PLAIN (a known gap) — no
    // border color yet (no path membership).
    expect(yesCard.style.borderLeft).toBe("");

    // Re-select the condition and move the chip to "when yes" via the
    // branch editor's row-select.
    await user.click(conditionCard);
    const chipSelect = screen.getByRole("combobox", {
      name: "Move Yes handler to a different branch",
    }) as HTMLSelectElement;
    expect(chipSelect.value).toBe("always");
    await user.selectOptions(chipSelect, "yes");

    // The Board re-renders live off the draft — the action card now
    // carries the "yes" path's border color.
    await waitFor(() => expect(boardCard("Yes handler").style.borderLeft).not.toBe(""));
  });

  it("Delete step: splicing a middle action out of the chain reconnects trigger -> delivery", async () => {
    const user = userEvent.setup();
    const client = makeP3cClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openP3cAutomation(user);

    // trigger -> action (anchored from nothing selected -> tail search)
    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Yes handler/ }));
    const actionCard = boardCard("Yes handler");
    await user.click(actionCard);

    // action -> delivery (anchored from the selected action)
    await user.click(screen.getByRole("button", { name: "+ Delivery" }));
    await user.click(screen.getByRole("button", { name: /Chat Delivery/ }));

    // Re-select the action and delete it.
    await user.click(boardCard("Yes handler"));
    await user.click(screen.getByRole("button", { name: "Delete step" }));
    await user.click(screen.getByRole("button", { name: "Delete" }));

    // The action card is gone; the delivery card is now unreachable-flag
    // free (a fresh plain edge spliced trigger -> delivery directly).
    expect(screen.queryByText("Yes handler")).toBeNull();
    expect(screen.getByText("Chat Delivery")).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Not connected to a trigger" })).toBeNull();
  });

  it("unreachable-step flags: a fan-in target with its only inbound edge removed is marked, then clears once reconnected (draft-validation flags)", async () => {
    const user = userEvent.setup();
    const client = makeP3cClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openP3cAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Yes handler/ }));
    await user.click(boardCard("Yes handler"));

    // Fan-in editor on the just-added action: uncheck its only inbound
    // source (the trigger).
    const inbound = screen.getByRole("checkbox") as HTMLInputElement;
    expect(inbound.checked).toBe(true);
    await user.click(inbound);

    await waitFor(() =>
      expect(screen.getByRole("img", { name: "Not connected to a trigger" })).toBeTruthy()
    );

    // Re-check it — the flag clears.
    await user.click(screen.getByRole("checkbox"));
    await waitFor(() =>
      expect(screen.queryByRole("img", { name: "Not connected to a trigger" })).toBeNull()
    );
  });

  it("the false-branch toggle: remove -> the exclusively-fed step flags unreachable -> restore brings the branch back", async () => {
    const user = userEvent.setup();
    const client = makeP3cClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openP3cAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Check" }));
    await user.click(screen.getByRole("button", { name: /Check overdue/ }));
    const conditionCard = boardCard("Check overdue");
    await user.click(conditionCard);

    // Add the "no" handler, anchored from the selected condition, then
    // label its edge "when no" via the branch editor.
    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /No handler/ }));
    await user.click(conditionCard);
    const noChipSelect = screen.getByRole("combobox", {
      name: "Move No handler to a different branch",
    }) as HTMLSelectElement;
    await user.selectOptions(noChipSelect, "no");

    // Remove the no branch.
    await user.click(screen.getByRole("button", { name: "Remove the no branch" }));
    await user.click(screen.getByRole("button", { name: "Remove" }));

    // "No handler" was exclusively fed by the removed branch — it's now
    // unreachable, flagged on the Board.
    await waitFor(() =>
      expect(screen.getByRole("img", { name: "Not connected to a trigger" })).toBeTruthy()
    );

    // Restore it.
    await user.click(conditionCard);
    await user.click(screen.getByRole("button", { name: "+ Add an outcome" }));
    expect(screen.getByRole("button", { name: "Remove the no branch" })).toBeTruthy();
  });

  it("container assignment moves a step into a loop body; the {each} hint becomes available there", async () => {
    const user = userEvent.setup();
    const client = makeP3cClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openP3cAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Check" }));
    await user.click(screen.getByRole("button", { name: /For each invoice/ }));
    const loopCard = boardCard("For each invoice");
    await user.click(loopCard);

    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Yes handler/ }));
    await user.click(boardCard("Yes handler"));

    // {each} shown-but-disabled before the move.
    expect(screen.getByTitle(/{each} isn't available here yet/)).toBeTruthy();

    const containerSelect = screen.getByLabelText("Inside loop") as HTMLSelectElement;
    const loopOption = within(containerSelect).getByText("For each invoice") as HTMLOptionElement;
    await user.selectOptions(containerSelect, loopOption);

    // Re-select the (now-nested) action — its {each} chip is available now.
    await user.click(boardCard("Yes handler"));
    await waitFor(() => expect(screen.getByTitle("Insert {each}")).toBeTruthy());
  });

  it("a condition step is now containable too (the invented exclusion is lifted); moving it into a loop body makes its {each} hint available", async () => {
    const user = userEvent.setup();
    const client = makeP3cClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openP3cAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Check" }));
    await user.click(screen.getByRole("button", { name: /For each invoice/ }));
    const loopCard = boardCard("For each invoice");
    await user.click(loopCard);

    await user.click(screen.getByRole("button", { name: "+ Check" }));
    await user.click(screen.getByRole("button", { name: /Check overdue/ }));
    await user.click(boardCard("Check overdue"));

    // The container select renders for a condition step now.
    expect(screen.getByLabelText("Inside loop")).toBeTruthy();
    // {each} shown-but-disabled before the move.
    expect(screen.getByTitle(/{each} isn't available here yet/)).toBeTruthy();

    const containerSelect = screen.getByLabelText("Inside loop") as HTMLSelectElement;
    const loopOption = within(containerSelect).getByText("For each invoice") as HTMLOptionElement;
    await user.selectOptions(containerSelect, loopOption);

    // Re-select the (now-nested) condition — its {each} chip is available now.
    await user.click(boardCard("Check overdue"));
    await waitFor(() => expect(screen.getByTitle("Insert {each}")).toBeTruthy());
  });

  it(
    "the full editing loop end-to-end: builds the design's 'Invoice watch' shape from scratch, fills the form until the payload is genuinely valid, and saves green",
    async () => {
      const user = userEvent.setup();
      const savedAutomation = { ...wiringFreshAutomation, updated_at: "2026-08-02T00:00:00Z" };
      const saveFn = vi.fn().mockResolvedValue(savedAutomation);
      const client = makeP3cClient({ saveAutomationGraph: saveFn });
      render(<AutomationsScreen client={client} onClose={vi.fn()} />);
      await openP3cAutomation(user);

      // trigger -> condition (nothing selected -> tail search to the trigger)
      await user.click(screen.getByRole("button", { name: "+ Check" }));
      await user.click(screen.getByRole("button", { name: /Check overdue/ }));
      const conditionCard = boardCard("Check overdue");
      await user.click(conditionCard);

      // Fill the condition's own params through the form: master's real `validate_graph` requires
      // `left_ref`/`operator`/`right` — an unfilled condition 422s with
      // `missing_condition_left_ref`/`invalid_condition_operator`, which the
      // PREVIOUS version of this test never fixed, so its "saves green"
      // claim came entirely from the mocked `saveAutomationGraph`, not from a
      // genuinely valid payload.
      // A single fireEvent.change for the braced value (curly braces are
      // special sequences to userEvent.type — same convention as the
      // condition-fields test above).
      fireEvent.change(screen.getByLabelText("Value"), {
        target: { value: "{trigger.days_overdue}" },
      });
      await user.selectOptions(screen.getByLabelText("Operator"), "gt");
      await user.type(screen.getByLabelText(/Compare against/), "0");

      // condition -> Yes handler, condition -> No handler (both anchored from
      // the selected condition card).
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /Yes handler/ }));
      await user.click(conditionCard);
      await user.click(screen.getByRole("button", { name: "+ Step" }));
      await user.click(screen.getByRole("button", { name: /No handler/ }));

      // Label both branches via the branch editor.
      await user.click(conditionCard);
      await user.selectOptions(
        screen.getByRole("combobox", { name: "Move Yes handler to a different branch" }),
        "yes"
      );
      await user.selectOptions(
        screen.getByRole("combobox", { name: "Move No handler to a different branch" }),
        "no"
      );

      // A single delivery, fed by BOTH handlers — Yes handler -> delivery via
      // (anchored from the selected Yes handler card), No handler ->
      // delivery via the fan-in editor's checkbox.
      await user.click(boardCard("Yes handler"));
      await user.click(screen.getByRole("button", { name: "+ Delivery" }));
      await user.click(screen.getByRole("button", { name: /Chat Delivery/ }));
      await user.click(boardCard("Chat Delivery"));
      await user.click(screen.getByRole("checkbox", { name: "No handler" }));

      // Both fan-in SOURCES need an output_key (master's
      // `missing_output_key_fan_in_source`): the delivery now
      // has two live inbound edges, so each of its sources must publish a
      // variable for the payload to actually pass the real validator.
      await user.click(boardCard("Yes handler"));
      await user.type(screen.getByLabelText("Output key (optional)"), "yes_result");
      await user.click(boardCard("No handler"));
      await user.type(screen.getByLabelText("Output key (optional)"), "no_result");

      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(saveFn).toHaveBeenCalled();
      const payload = saveFn.mock.calls[0][1] as {
        steps: {
          id: string;
          role: string;
          block_id: string;
          params: Record<string, unknown>;
          output_key: string | null;
        }[];
        edges: { from_step_id: string; to_step_id: string; outcome_key: string | null }[];
        paths: { outcome_key: string; when: string }[];
      };
      expect(payload.steps).toHaveLength(5); // trigger, condition, yes, no, delivery
      expect(payload.paths).toHaveLength(2);

      const conditionStepId = payload.steps.find((s) => s.block_id === wiringConditionBlock.id)?.id;
      const yesStepId = payload.steps.find((s) => s.block_id === wiringYesBlock.id)?.id;
      const noStepId = payload.steps.find((s) => s.block_id === wiringNoBlock.id)?.id;
      const deliveryStepId = payload.steps.find((s) => s.block_id === wiringDeliveryBlock.id)?.id;

      // The condition's params round-trip through the form into the payload
      // — this is what makes the payload genuinely valid, not just shaped
      // right.
      const conditionStepPayload = payload.steps.find((s) => s.id === conditionStepId);
      expect(conditionStepPayload?.params).toMatchObject({
        left_ref: "{trigger.days_overdue}",
        operator: "gt",
        right: "0",
      });

      // Both fan-in sources carry the output_key the form set.
      const yesStepPayload = payload.steps.find((s) => s.id === yesStepId);
      const noStepPayload = payload.steps.find((s) => s.id === noStepId);
      expect(yesStepPayload?.output_key).toBe("yes_result");
      expect(noStepPayload?.output_key).toBe("no_result");

      const yesEdge = payload.edges.find(
        (e) => e.from_step_id === conditionStepId && e.to_step_id === yesStepId
      );
      const noEdge = payload.edges.find(
        (e) => e.from_step_id === conditionStepId && e.to_step_id === noStepId
      );
      expect(yesEdge?.outcome_key).toBe("yes");
      expect(noEdge?.outcome_key).toBe("no");

      // Fan-in: the delivery has TWO live inbound edges.
      const deliveryInbound = payload.edges.filter((e) => e.to_step_id === deliveryStepId);
      expect(deliveryInbound.map((e) => e.from_step_id).sort()).toEqual(
        [yesStepId, noStepId].sort()
      );

      // Save resolved cleanly — no error banner, draft settles clean.
      expect(screen.queryByText(/Couldn't save/)).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
    },
    LONG_UI_WALK_TIMEOUT_MS
  );
});

describe("AutomationsScreen — Validate", () => {
  const validateAutomation = {
    id: "auto-validate",
    display_name: "Validate Me",
    enabled: true,
    status: "active",
    last_run_at: null,
    created_at: "2026-08-01T00:00:00Z",
    updated_at: "2026-08-01T00:00:00Z",
    steps: [
      {
        id: "step-trigger",
        block_id: stubScheduledBlock.id,
        role: "trigger",
        position: 0,
        params: { cron: "0 8 * * *" },
        output_key: null,
        container_step_id: null,
        next_run_at: null,
        blocked_write_tools: [],
      },
    ],
    edges: [],
    paths: [],
  };

  function makeValidateClient(overrides: Record<string, unknown> = {}) {
    return {
      listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
      listAutomations: vi.fn().mockResolvedValue([validateAutomation]),
      // Explicit per-kind mock (not makeListAutomationBlocks' 2-arg
      // shorthand) — that helper falls back to the action list for ANY
      // kind besides trigger/delivery, which would ALSO seed the picker's
      // condition/for_each groups with "Daily Digest" and break the
      // `/Daily Digest/` button-name query below (multiple matches).
      listAutomationBlocks: vi.fn((kind?: string) => {
        if (kind === "trigger") return Promise.resolve([stubScheduledBlock]);
        if (kind === "delivery" || kind === "condition" || kind === "for_each") {
          return Promise.resolve([]);
        }
        return Promise.resolve([stubBlock]);
      }),
      getAutomation: vi.fn().mockResolvedValue(validateAutomation),
      saveAutomationGraph: vi.fn(),
      validateAutomationGraph: vi.fn(),
      createAutomation: vi.fn(),
      updateAutomation: vi.fn(),
      deleteAutomation: vi.fn(),
      runAutomation: vi.fn(),
      resumeAutomation: vi.fn(),
      rotateWebhookSecret: vi.fn(),
      ...overrides,
    } as unknown as Parameters<typeof AutomationsScreen>[0]["client"];
  }

  async function openValidateAutomation(user: ReturnType<typeof userEvent.setup>) {
    await waitFor(() => expect(screen.getByText("Validate Me")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());
  }

  it("pins the returned issues via the SAME panel Save's 422 uses — without saving", async () => {
    const user = userEvent.setup();
    const issues = [
      {
        code: "no_runnable_steps",
        message: "Saving would leave this automation with nothing to run.",
        step_id: null,
      },
    ];
    const validateFn = vi.fn().mockResolvedValue({ issues });
    const saveFn = vi.fn();
    const client = makeValidateClient({
      validateAutomationGraph: validateFn,
      saveAutomationGraph: saveFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    await user.click(screen.getByRole("button", { name: "Validate" }));

    await waitFor(() => expect(screen.getByText(/Couldn't save — 1 issue/)).toBeTruthy());
    expect(screen.getByText(/nothing to run/)).toBeTruthy();
    expect(validateFn).toHaveBeenCalledTimes(1);
    // Never saved — Validate is read-only.
    expect(saveFn).not.toHaveBeenCalled();
  });

  it("an empty result shows a brief 'no issues found' confirmation", async () => {
    const user = userEvent.setup();
    const validateFn = vi.fn().mockResolvedValue({ issues: [] });
    const client = makeValidateClient({ validateAutomationGraph: validateFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    await user.click(screen.getByRole("button", { name: "Validate" }));

    await waitFor(() => expect(screen.getByText(/no issues found/i)).toBeTruthy());
    expect(screen.queryByText(/Couldn't save/)).toBeNull();
  });

  it("respects the saving freeze — disabled while a Save is in flight", async () => {
    const user = userEvent.setup();
    let resolveSave: (v: unknown) => void = () => {};
    const saveFn = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveSave = resolve;
        })
    );
    const client = makeValidateClient({ saveAutomationGraph: saveFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    // Dirty the draft so Save is clickable, then start a save that never
    // resolves on its own.
    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByRole("button", { name: "Validate" })).toBeDisabled());

    resolveSave({ ...validateAutomation, updated_at: "2026-08-02T00:00:00Z" });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Validate" })).not.toBeDisabled()
    );
  });

  it("also disables itself while its own call is in flight", async () => {
    const user = userEvent.setup();
    let resolveValidate: (v: unknown) => void = () => {};
    const validateFn = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveValidate = resolve;
        })
    );
    const client = makeValidateClient({ validateAutomationGraph: validateFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    await user.click(screen.getByRole("button", { name: "Validate" }));
    expect(screen.getByRole("button", { name: "Validating…" })).toBeDisabled();

    resolveValidate({ issues: [] });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Validate" })).not.toBeDisabled()
    );
  });

  it("disables Save while a Validate is in flight (the symmetric half of the freeze)", async () => {
    const user = userEvent.setup();
    let resolveValidate: (v: unknown) => void = () => {};
    const validateFn = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveValidate = resolve;
        })
    );
    const client = makeValidateClient({ validateAutomationGraph: validateFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    // Dirty the draft so Save WOULD be clickable if the validating freeze
    // didn't exist.
    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));

    await user.click(screen.getByRole("button", { name: "Validate" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    resolveValidate({ issues: [] });
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled());
  });

  it("editing a NEW delivery/webhook step's Target URL clears a prior clean-Validate confirmation", async () => {
    const user = userEvent.setup();
    const validateFn = vi.fn().mockResolvedValue({ issues: [] });
    const client = makeValidateClient({
      validateAutomationGraph: validateFn,
      // Extends the default (delivery: []) mock so the SEND picker column
      // offers the webhook delivery block this reproduction needs.
      listAutomationBlocks: vi.fn((kind?: string) => {
        if (kind === "trigger") return Promise.resolve([stubScheduledBlock]);
        if (kind === "delivery") return Promise.resolve([stubDeliveryWebhookBlock]);
        if (kind === "condition" || kind === "for_each") return Promise.resolve([]);
        return Promise.resolve([stubBlock]);
      }),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    await user.click(screen.getByRole("button", { name: "+ Delivery" }));
    await user.click(screen.getByRole("button", { name: /Webhook Delivery/ }));
    const deliveryCard = screen
      .getByText("Webhook Delivery")
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(deliveryCard);
    await user.type(screen.getByLabelText("Target URL"), "https://good.example.com/hook");

    await user.click(screen.getByRole("button", { name: "Validate" }));
    await waitFor(() => expect(screen.getByText(/no issues found/i)).toBeTruthy());

    // Validate's own click does NOT deselect the card or close the panel
    // (AutomationBoard's click-away excludes the toolbar's Validate button
    // the same way it excludes Save) — the Target URL field is still right
    // there to keep typing into.
    // The Target URL side map changes the SAVE/VALIDATE payload without
    // replacing `draft` (a deliberate side map — see useAutomationDraft's
    // docstring) — the control case (an ordinary param edit) already
    // clears the banner; this reproduces the gap where it previously
    // did not, and pins the fix.
    await user.type(screen.getByLabelText("Target URL"), "-edited");

    expect(screen.queryByText(/no issues found/i)).toBeNull();
  });

  it("clicking Validate does not deselect the card or close the config panel; the returned issue pins to the still-open panel's field (same class as the Save exclusion)", async () => {
    const user = userEvent.setup();
    const triggerStepId = "step-trigger";
    const validateFn = vi.fn().mockResolvedValue({
      issues: [
        {
          code: "duplicate_output_key",
          message: "output_key must be unique across the automation.",
          step_id: triggerStepId,
        },
      ],
    });
    const client = makeValidateClient({ validateAutomationGraph: validateFn });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    const triggerCard = screen
      .getByText("Scheduled")
      .closest("[data-automation-board-card]") as HTMLElement;
    await user.click(triggerCard);
    expect(triggerCard.style.border).toContain("1.5px");
    expect(screen.getByText("WHEN · TRIGGER")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Validate" }));

    await waitFor(() =>
      expect(screen.getByText("output_key must be unique across the automation.")).toBeTruthy()
    );
    // Selection and panel survive — mirrors the identical Save-exclusion
    // assertion ("clicking Save does not deselect the card or close the
    // config panel..."). Never deselected in between, so the message pins
    // straight to its field (the code -> field mapping table) rather than
    // landing in the panel-level "Couldn't save" list.
    expect(triggerCard.style.border).toContain("1.5px");
    expect(screen.getByText("WHEN · TRIGGER")).toBeTruthy();
    expect(screen.queryByText(/Couldn't save/)).toBeNull();
  });

  it("a validate followed by a save doesn't double-render issues", async () => {
    const user = userEvent.setup();
    const validateFn = vi.fn().mockResolvedValue({ issues: [] });
    const saveFn = vi.fn().mockRejectedValue(
      new AutomationGraphValidationError([
        {
          code: "no_runnable_steps",
          message: "Saving would leave this automation with nothing to run.",
          step_id: null,
        },
      ])
    );
    const client = makeValidateClient({
      validateAutomationGraph: validateFn,
      saveAutomationGraph: saveFn,
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await openValidateAutomation(user);

    // A clean Validate first — shows the confirmation.
    await user.click(screen.getByRole("button", { name: "Validate" }));
    await waitFor(() => expect(screen.getByText(/no issues found/i)).toBeTruthy());

    // Dirty the draft and Save — it 422s.
    await user.click(screen.getByRole("button", { name: "+ Step" }));
    await user.click(screen.getByRole("button", { name: /Daily Digest/ }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByText(/Couldn't save — 1 issue/)).toBeTruthy());
    // The stale "no issues found" confirmation is gone — only ONE
    // rendering of the current state is ever shown at once.
    expect(screen.queryByText(/no issues found/i)).toBeNull();
  });
});

describe("AutomationsScreen — tells the host about changes (onAutomationsChanged)", () => {
  it("delete", async () => {
    const user = userEvent.setup();
    const onAutomationsChanged = vi.fn();
    render(
      <AutomationsScreen
        client={makeClient()}
        onClose={vi.fn()}
        onAutomationsChanged={onAutomationsChanged}
      />
    );
    await waitFor(() => expect(screen.getByText("My Digest")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /delete automation/i }));
    expect(onAutomationsChanged).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalledOnce());
  });

  it("resume", async () => {
    const user = userEvent.setup();
    const onAutomationsChanged = vi.fn();
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([stubAutomationError]),
      resumeAutomation: vi.fn().mockResolvedValue({ ...stubAutomationError, status: "active" }),
    });
    render(
      <AutomationsScreen
        client={client}
        onClose={vi.fn()}
        onAutomationsChanged={onAutomationsChanged}
      />
    );
    await waitFor(() => expect(screen.getByText("Broken Digest")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /resume automation/i }));
    await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalledOnce());
  });

  it("create (the starter flow)", async () => {
    const user = userEvent.setup();
    const onAutomationsChanged = vi.fn();
    const created = { ...stubAutomation, id: "auto-starter", display_name: "My New Automation" };
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      createAutomation: vi.fn().mockResolvedValue(created),
      getAutomation: vi.fn().mockResolvedValue(created),
    });
    render(
      <AutomationsScreen
        client={client}
        onClose={vi.fn()}
        onAutomationsChanged={onAutomationsChanged}
      />
    );
    await waitFor(() => expect(screen.getByText(/No automations yet/)).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /New/ }));
    await user.click(await screen.findByRole("button", { name: /Persona One/ }));
    await user.type(screen.getByLabelText("Name"), "My New Automation");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(onAutomationsChanged).toHaveBeenCalledOnce());
  });
});
