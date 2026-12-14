/**
 * The original "reveals the rotated secret once…"
 * test in AutomationInstanceScreen.test.tsx only exercised
 * WebhookCredentialsSection's OWN local reveal state; it never rendered
 * (and so could never be sensitive to) `automation.webhooks[i].secret`
 * itself, so `handleRotateWebhook`'s secret-stripping line
 * (`webhooks: (updated.webhooks ?? []).map((w) => ({ ...w, secret: null
 * }))`) had zero coverage — deleting it entirely left every existing
 * test green, because the REAL `WebhookCredentialsSection` structurally
 * never reads `.secret` off its `webhooks` prop (only off its own local
 * post-rotate state), so no DOM assertion through it can ever be
 * sensitive to that prop's value.
 *
 * This file closes the gap the only way that's actually possible: mock
 * `WebhookCredentialsSection` — the one component this file's own
 * subject (`AutomationInstanceScreen`) hands the prop to — as a thin
 * stand-in that (a) records every `webhooks` prop it's rendered with and
 * (b) exposes a button that calls the REAL `onRotate` prop, so the REAL
 * `handleRotateWebhook` in `AutomationInstanceScreen` still runs
 * end-to-end. Everything except this one seam is real.
 */
import type { CollHiveClient } from "@collhive/api-client";
import type { WebhookCredentialOut } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationInstanceScreen from "./AutomationInstanceScreen";

const capturedWebhooksByRender: WebhookCredentialOut[][] = [];

vi.mock("./WebhookCredentialsSection", () => ({
  default: (props: {
    webhooks: WebhookCredentialOut[];
    onRotate: (token: string) => Promise<WebhookCredentialOut[]>;
  }) => {
    capturedWebhooksByRender.push(props.webhooks);
    return (
      <button
        type="button"
        data-testid="fake-rotate-trigger"
        onClick={() => void props.onRotate(props.webhooks[0]?.rotate_token ?? "")}
      >
        fake rotate
      </button>
    );
  },
}));

const AUTOMATION = {
  id: "auto-1",
  instance_id: "inst-1",
  blueprint_id: "auto-1",
  display_name: "Webhook Digest",
  enabled: true,
  status: "active",
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  steps: [
    {
      id: "step-trigger",
      block_id: "block-trigger",
      role: "trigger",
      position: 0,
      params: {},
      output_key: null,
      container_step_id: null,
      next_run_at: null,
    },
  ],
  edges: [],
  paths: [],
  webhooks: [
    {
      step_id: "step-trigger",
      rotate_token: "step-trigger",
      step_name: "Webhook Trigger",
      url: "https://collhive.example/api/automations/webhooks/abc",
      auth_mode: "token",
      signature_header: null,
      secret: null,
    },
  ],
};

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    getAutomation: vi.fn().mockResolvedValue(AUTOMATION),
    getInstance: vi.fn().mockResolvedValue(AUTOMATION),
    listAutomationRuns: vi.fn().mockResolvedValue([]),
    listBlueprints: vi.fn().mockResolvedValue([{ id: "auto-1", enableable: true }]),
    listAutomationBlocks: vi.fn().mockResolvedValue([]),
    rotateInstanceWebhookSecret: vi.fn().mockResolvedValue({
      ...AUTOMATION,
      webhooks: [{ ...AUTOMATION.webhooks[0], secret: "PLAINTEXT-SECRET-MUST-NOT-PERSIST" }],
    }),
    rotateWebhookSecret: vi.fn(),
    ...overrides,
  } as unknown as Parameters<typeof AutomationInstanceScreen>[0]["client"];
}

describe("AutomationInstanceScreen — rotate secret-stripping", () => {
  it("never passes a plaintext secret to WebhookCredentialsSection on the render AFTER a rotate resolves (mutation-provable)", async () => {
    const user = userEvent.setup();
    capturedWebhooksByRender.length = 0;
    const client = makeClient();

    render(
      <AutomationInstanceScreen
        client={client as unknown as CollHiveClient}
        automationId="auto-1"
        onClose={vi.fn()}
        onOpenThread={vi.fn()}
        onEditPrivate={vi.fn()}
        onDeleted={vi.fn()}
      />
    );

    await waitFor(() => expect(screen.getByTestId("fake-rotate-trigger")).toBeTruthy());

    await user.click(screen.getByTestId("fake-rotate-trigger"));

    await waitFor(() => expect(client.rotateInstanceWebhookSecret).toHaveBeenCalledOnce());
    // Let the state update from the rotate response actually commit and
    // re-render WebhookCredentialsSection with the new `webhooks` prop.
    await waitFor(() => expect(capturedWebhooksByRender.length).toBeGreaterThan(1));

    const latest = capturedWebhooksByRender[capturedWebhooksByRender.length - 1];
    expect(latest[0].secret).toBeNull();
    // Belt-and-suspenders: the plaintext must never have reached ANY
    // render this component produced, not just the latest one.
    for (const webhooks of capturedWebhooksByRender) {
      for (const w of webhooks) {
        expect(w.secret).not.toBe("PLAINTEXT-SECRET-MUST-NOT-PERSIST");
      }
    }
  });
});
